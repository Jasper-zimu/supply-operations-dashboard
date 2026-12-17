"""读取已发布的积分与对应事实，按固定批次生成机器人所需的供应商报表。"""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from zipfile import BadZipFile

import pyarrow.parquet as pq

from .abnormal_details import shortage_evidence
from .score_facts import read_local_facts
from .shortage_revocations import in_window, read_shortage_revocations, revoked_shortage
from .storage import encode
from .xlsx_reader import iter_rows


DETAIL_LAYOUT = 2
METRICS = ('shortage', 'late')
SHORTAGE_SHEET = '商责缺品率明细'
SHIPPING_SHEET = '准时发货异常明细'
SHORTAGE_HEADERS = ['考核日期', '业务日期', '供应商代号', '牵牛花sku', '商责异常类型',
                    '商品名称', '商品规格', '采购spu', '采购sku', '供应来源', '门店名称']
SHIPPING_HEADERS = ['考核日期', '业务日期', '供应商代号', 'mtSku', '异常类型', '采购渠道',
                    '渠道订单编号', '支付时间', '发货时间', '揽收时间', '发货判定时间',
                    'SKU净实付金额', '金额状态']
FEEDBACK_SHEET = '负反馈明细'
FEEDBACK_HEADERS = ['考核周期', '供应商代号', '商品名称', 'SPU', '用户反馈原声']
LABELS = {'shortage': '商责缺品', 'late': '48H准时发货', 'feedback': '商品负反馈',
          'weekly': '周结算', 'manual': '人工调整'}


class ReportPending(ValueError):
    """选定版本的日考核事实或明细尚未齐备。"""


def _table(headers, rows):
    return dict(headers=headers, rows=rows)


def _shortage_table(rows):
    kept = [index for index, header in enumerate(SHORTAGE_HEADERS)
            if header not in ('采购spu', '采购sku')
            or any(row[index] is not None and str(row[index]).strip() for row in rows)]
    return _table([SHORTAGE_HEADERS[index] for index in kept],
                  [[row[index] for index in kept] for row in rows])


@lru_cache(maxsize=8)
def _read_product_catalog(path, digest):
    with path.open('rb') as source:
        if sha256(source.read()).hexdigest() != digest:
            return {}
    products = defaultdict(lambda: (set(), set()))
    for row in iter_rows(path, required=('SKU编码',), optional=('商品名称', '规格名称')):
        sku = row['SKU编码']
        if sku:
            for values, column in zip(products[sku], ('商品名称', '规格名称')):
                if row.get(column):
                    values.add(row[column])
    return {sku: tuple(next(iter(values)) if len(values) == 1 else None for values in fields)
            for sku, fields in products.items()}


def _shortage_product_catalog(data):
    source = next((item for item in data.get('provenance', {}).get('files', [])
                   if item.get('role') == 'master'), None)
    if source is None:
        return {}
    path = Path(source['path'])
    try:
        stat = path.stat()
        if stat.st_size != source['size'] or stat.st_mtime_ns != source['mtime_ns']:
            return {}
        return _read_product_catalog(path, source['sha256'])
    except (OSError, ValueError, BadZipFile):
        return {}


def _read_parquet(path, columns, required):
    with pq.ParquetFile(path) as source:
        available = set(source.schema_arrow.names)
        if not required <= available:
            raise ReportPending('异常明细字段待补齐')
        for batch in source.iter_batches(columns=sorted(set(columns) & available), batch_size=32768):
            yield from batch.to_pylist()


def _detail_rows(detail_path, metric, day, business, facts, *, products=None, revocations=()):
    rows = defaultdict(list)
    codes_and_identity = {'supplier_no', 'identity'}
    if metric == 'shortage':
        columns = codes_and_identity | set(SHORTAGE_HEADERS[3:]) | {'货源异常分类', '二级分类', '计划状态说明'}
        required = codes_and_identity | {'牵牛花sku', '计划状态说明'}
    else:
        columns = codes_and_identity | set(SHIPPING_HEADERS[3:]) | {'备注状态'}
        required = codes_and_identity | {'mtSku', '备注状态', '渠道订单编号', '采购渠道'}
    for row in _read_parquet(detail_path, columns, required):
        code = str(row.get('supplier_no') or '').strip()
        if row.get('identity') != 'partner' or code not in facts:
            continue
        if metric == 'shortage':
            reason, merchant = shortage_evidence(row, 'web_shortage')
            if merchant and not revoked_shortage(revocations, row):
                sku = str(row['牵牛花sku']).strip()
                name, spec = (products or {}).get(sku, (None, None))
                rows[code].append([day, business, code, sku, reason,
                                   row.get('商品名称') or name, row.get('商品规格') or spec,
                                   *[row.get(field) for field in SHORTAGE_HEADERS[7:]]])
        else:
            status = row['备注状态']
            if status in ('超时发货', '延迟未发'):
                rows[code].append([day, business, code, str(row['mtSku']), status,
                                   *[row.get(field) for field in SHIPPING_HEADERS[5:]]])
    for code, fact in facts.items():
        if {str(row[3]).strip() for row in rows.get(code, [])} != set(fact['skus']):
            raise ReportPending('发布批次的异常明细正在核对')
    return dict(rows)


def _read_details(data_dir, days, end, *, refresh=None):
    revocations = read_shortage_revocations(data_dir)
    batches, metadata = read_local_facts(data_dir, asof=end, refresh=refresh, revocations=revocations)
    batch_rows = {(day.isoformat(), metric): rows for metric, day, rows in batches}
    sources = metadata.get('batch_sources', {})
    database = (Path(data_dir) / 'results.sqlite3').resolve()
    output = {}
    with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=5) as connection:
        connection.execute('PRAGMA query_only=ON')
        for day in days:
            for metric, role in [('shortage', 'web_shortage'), ('late', 'timeliness_orders')]:
                proof = sources.get(day, {}).get(metric)
                if not proof:
                    raise ReportPending('日报指标尚未出齐')
                identity = proof['source_result_id']
                business = proof['business_date']
                record = connection.execute('SELECT data FROM results WHERE id=? AND business_date=?',
                                            (identity, business)).fetchone()
                if record is None:
                    raise ReportPending('已发布的计算结果暂不可读取')
                data = json.loads(record[0])
                if metric == 'late' and data.get('provenance', {}).get('timeliness_basis') != 'shipping48h_daily':
                    raise ReportPending('48H准时发货结果等待发布')
                facts = {str(row['supplier_no']): row for row in batch_rows[day, metric]}
                products = _shortage_product_catalog(data) if metric == 'shortage' and any(
                    fact['skus'] for fact in facts.values()) else None
                detail_path = data['details'][role]
                if metric == 'late' and day in metadata.get('refreshed_details', {}):
                    from .pickup_history import _verify
                    detail_path = metadata['refreshed_details'][day]
                    _verify(dict(metadata['batch_proofs'][day][metric][0], path=detail_path))
                day_revocations = in_window(revocations, business, business) if metric == 'shortage' else ()
                details = _detail_rows(detail_path, metric, day, business, facts,
                                       products=products, revocations=day_revocations)
                output[day, metric] = dict(result_id=identity, facts=facts, details=details)
    return output


def _rate(value):
    return '无应考核量' if value is None else f'{value:.2%}'


def _points(value, signed=False):
    return format(Decimal(str(value)).normalize(), '+f' if signed else 'f')


def _balance(supplier, day):
    events = [row for row in supplier['events'] if row['day'] <= day]
    return events[-1]['closing'] if events else 100


def _count(value):
    return int(Decimal(str(value or 0)))


def _daily_supplier(supplier, day, metrics, details):
    code = supplier['supplier_no']
    shortage = metrics['shortage']
    shipping = metrics['late']
    shortage_batch = details[day, 'shortage']
    shipping_batch = details[day, 'late']
    audit = shortage_batch['facts'].get(code, {}).get('audit', {})
    shipping_audit = shipping_batch['facts'].get(code, {}).get('audit', {})
    bad_shortage = shortage_batch['details'].get(code, [])
    bad_shipping = shipping_batch['details'].get(code, [])
    supply = _count(audit.get('original_denominator'))
    total_shortage = _count(audit.get('effective_total_shortage'))
    shortage_denominator = _count(shortage['denominator'])
    shortage_numerator = _count(shortage['numerator'])
    summary = {
        '供应商代号': code, '缺品sku数': total_shortage, '供给sku数': supply,
        '考核供给sku数': shortage_denominator, '缺品率': total_shortage / shortage_denominator if shortage_denominator else None,
        '缺品率计算说明': '货源已切换，按总缺品SKU数作为考核分母' if audit.get('denominator_fallback') else '',
        '商责缺品sku数': shortage_numerator, '商责缺品率': shortage['rate'],
        '准时发货率': shipping['rate'], '准时发货SKU数': _count(shipping['numerator']),
        '应考核SKU数': _count(shipping['denominator']),
        '超时发货订单数': sum(row[4] == '超时发货' for row in bad_shipping),
        '延迟未发订单数': sum(row[4] == '延迟未发' for row in bad_shipping),
        '未准时SKU净实付金额': shipping_audit.get('late_net_paid'),
        '未准时金额状态': shipping_audit.get('late_amount_status') or ('无异常' if not bad_shipping else '待核查'),
        '当前剩余分数': _balance(supplier, day),
    }
    text = '\n'.join([
        f'{day} 供应商日报',
        f'商责缺品率：{_rate(shortage["rate"])}（{shortage_numerator}/{shortage_denominator} SKU）',
        f'48H准时发货率：{_rate(shipping["rate"])}（{summary["准时发货SKU数"]}/{summary["应考核SKU数"]} SKU）',
        f'当前剩余分数：{_points(summary["当前剩余分数"])}',
    ])
    return dict(supplier_no=code, supplier_name=supplier['supplier'], text=text, summary=summary,
                actionable=bool(bad_shortage or bad_shipping),
                details={SHORTAGE_SHEET: _shortage_table(bad_shortage),
                         SHIPPING_SHEET: _table(SHIPPING_HEADERS, bad_shipping)})


_FEEDBACK_FIELDS = ('商品名称', 'SPU', '反馈内容')
_PHONE = re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)')
_ADDRESS = re.compile(r'((?:收货|配送|退货|家庭|联系)地址[：:][ \t]*)[^\r\n]+')
_LOCAL_PATH = re.compile(r'(?:\b[A-Za-z]:[\\/]|\\\\)[^\s，。；、]+')
_UNSUPPORTED_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')


def _feedback_cell(value):
    value = _UNSUPPORTED_XML.sub('', str(value or ''))
    value = _PHONE.sub('【手机号已隐去】', value)
    value = _ADDRESS.sub(r'\1【地址已隐去】', value)
    return _LOCAL_PATH.sub('【本机路径已隐去】', value).replace('\r\n', '\n').replace('\r', '\n')


def _weekly_feedback_rows(data_dir, period, suppliers):
    from .supplier_score import _safe, catalogue

    start, end, identity = (period[key] for key in ('start', 'end', 'id'))
    expected = {}
    for supplier in suppliers:
        number = supplier['supplier_no']
        records = [item for item in supplier['feedback']
                   if item['id'] == f'{identity}:{number}' and item['start'] == start and item['end'] == end]
        rows = [detail for item in records for detail in item['details']]
        if rows:
            expected[number] = Counter((row['product'], row['spu'], row['content']) for row in rows)
    if not expected:
        return {}

    database = (Path(data_dir) / 'results.sqlite3').resolve()
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=5)) as connection:
        connection.execute('BEGIN')
        archived = connection.execute(
            "SELECT payload FROM feedback_versions WHERE id=? AND kind='period' AND start=? AND end=?",
            (identity, start, end)).fetchone()
        if archived is None:
            raise ReportPending('已发布的负反馈原声版本暂不可读取')
        payload = json.loads(archived[0])
        _, historic_aliases = catalogue(connection, asof=end)
        _, aliases = catalogue(connection)

    codes = {}
    for score in payload['scores']:
        code = score['code']
        matches = historic_aliases.get(code) or aliases.get(code) or ({code} if code in expected else set())
        if len(matches) == 1 and (number := next(iter(matches))) in expected:
            codes[code] = number
    raw_by_supplier = defaultdict(list)
    for sample in payload['examples']:
        if sample['code'] in codes:
            raw = sample['raw']
            raw_by_supplier[codes[sample['code']]].append(tuple(str(raw.get(key) or '') for key in _FEEDBACK_FIELDS))
    if any(Counter(tuple(map(_safe, row)) for row in raw_by_supplier[number]) != visible
           for number, visible in expected.items()):
        raise ReportPending('负反馈原声与已发布版本或供应商归属不一致，请核对后重试')
    return {number: [[f'{start} 至 {end}', number, _feedback_cell(product), spu, _feedback_cell(voice)]
                     for product, spu, voice in rows] for number, rows in raw_by_supplier.items()}


def _weekly_supplier(supplier, week, periods, details, feedback_rows):
    code = supplier['supplier_no']
    first, last = periods[0], periods[-1]
    previous_day = (date.fromisoformat(first) - timedelta(days=1)).isoformat()
    opening, closing = _balance(supplier, previous_day), _balance(supplier, last)
    events = [row for row in supplier['events'] if first <= row['day'] <= last]
    week_events = [item for row in events if row['kind'] == 'weekly' for item in row.get('components', [])]
    changes = {item['metric']: item['points_delta'] for item in week_events}
    metrics = week['metrics']
    feedback = week['feedback_score']
    voices = [row for row in feedback_rows if row[4].strip()]
    spu_count = len({row[3] for row in voices if row[3]})
    delta = round(closing - opening, 6)
    summary = {
        '供应商代号': code, '考核开始日': first, '考核结束日': last,
        '周商责缺品率': metrics['shortage']['rate'], '周商责缺品SKU数': metrics['shortage']['numerator'],
        '周缺品考核SKU数': metrics['shortage']['denominator'],
        '周48H准时发货率': metrics['late']['rate'], '周准时发货SKU数': metrics['late']['numerator'],
        '周发货考核SKU数': metrics['late']['denominator'],
        '商品负反馈得分': feedback, '负反馈原声条数': len(voices), '负反馈涉及SPU数': spu_count,
        '上周期分数': opening, '本周期分数': closing, '本周积分变动': delta,
    }
    text = [f'{week["week_start"]} 至 {last} 供应商周报']
    for key in METRICS:
        value = metrics[key]
        text.append(f'{LABELS[key]}率：{_rate(value["rate"])}（{_count(value["numerator"])}/{_count(value["denominator"])} SKU），周加减分 {_points(changes.get(key, 0), True)}')
    feedback_text = '本周无评分记录' if feedback is None else _points(feedback)
    feedback_note = (f'本周收录 {len(voices)} 条负反馈原声，涉及 {spu_count} 个 SPU，详见附件「负反馈明细」。'
                     if voices else '本周暂无原声记录。')
    text.extend([f'商品负反馈得分：{feedback_text}', feedback_note,
                 f'本周积分变动：{_points(delta, True)}',
                 f'上周期分数：{_points(opening)}',
                 f'本周期分数：{_points(closing)}'])
    points = [[row['day'], LABELS.get(row['metric'], row['metric']),
               row['opening'], row['applied_delta'], row['closing'], row.get('reason')] for row in events]
    return dict(supplier_no=code, supplier_name=supplier['supplier'], text='\n'.join(text), summary=summary,
                actionable=True, details={
                    SHORTAGE_SHEET: _shortage_table([
                        row for day in periods for row in details[day, 'shortage']['details'].get(code, [])]),
                    SHIPPING_SHEET: _table(SHIPPING_HEADERS, [
                        row for day in periods for row in details[day, 'late']['details'].get(code, [])]),
                    '积分变动': _table(['考核日期', '指标', '变动前分数', '实际加减分', '变动后分数', '说明'], points),
                    FEEDBACK_SHEET: _table(FEEDBACK_HEADERS, feedback_rows),
                })


def _current_group_codes(data_dir, snapshot):
    latest = max((row for row in snapshot.get('days', []) if row['metric'] == 'shortage'),
                 key=lambda row: row['dashboard_date'], default=None)
    if latest is None:
        return {}
    database = (Path(data_dir) / 'results.sqlite3').resolve()
    with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=5) as connection:
        result = connection.execute(
            'SELECT m.payload FROM results r JOIN mappings m ON m.id=r.mapping_version WHERE r.id=?',
            (latest['result_id'],),
        ).fetchone()
    if result is None:
        return {}
    return _unique_group_codes(json.loads(result[0]))


def _unique_group_codes(mapping):
    candidates = defaultdict(set)
    owners = defaultdict(set)
    for row in mapping.get('suppliers', {}).values():
        number = str(row.get('supplier_no') or '').strip()
        code = str(row.get('code') or '').strip()
        if row.get('identity') == 'partner' and number and code and number != code:
            candidates[number].add(code)
            owners[code.casefold()].add(number)
    return {number: code for number, codes in candidates.items() if len(codes) == 1
            for code in codes if len(owners[code.casefold()]) == 1}


def build_report(data_dir, snapshot, period, on_date):
    """以一次公开快照对齐指定日报和周报的分数、分子分母与明细。"""
    selected = date.fromisoformat(on_date) if isinstance(on_date, str) else on_date
    if period not in ('daily', 'weekly'):
        raise ValueError('报表周期必须为daily或weekly')
    weekly = period == 'weekly'
    first = selected - timedelta(days=selected.weekday()) if weekly else selected
    end = first + timedelta(days=6) if weekly else selected
    response = dict(detail_layout=DETAIL_LAYOUT, status='waiting', reason='暂无周报数据' if weekly else '暂无日报数据',
                    period=period, start=first.isoformat(), end=end.isoformat(), version='', suppliers=[])
    score = snapshot['supplier_assessment']
    scoring_start = date.fromisoformat(score['start_date'])
    asof = date.fromisoformat(score['asof'])
    if not score['suppliers'] or end < scoring_start or end > asof or weekly and end == asof:
        return response
    feedback = next((row for row in score.get('feedback_periods', []) if row['start'] == response['start']
                     and row['end'] == response['end']), None)
    if weekly and not feedback:
        return response
    from .weekly_shipping import read_refresh, refresh_root, report_week_ready
    registry = read_refresh(data_dir)
    published_refresh = score.get('shipping_refresh', {})
    if weekly:
        try:
            schedule = json.loads((refresh_root(data_dir)/'schedule.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            schedule = None
        if not report_week_ready(published_refresh, registry, response['start'], response['end'], pending=schedule):
            return dict(response, reason='等待最新订单发货回刷及发布')
        week_refresh = registry['weeks'][response['start']]
        response.update(shipping_refresh_version=week_refresh['version'],
                        shipping_source_date=week_refresh.get('source_date'))
    if registry['version'] != published_refresh.get('version', ''):
        return dict(response, reason='等待发货回刷版本发布')
    effective_first = max(first, scoring_start)
    days = [(effective_first + timedelta(days=i)).isoformat() for i in range((end - effective_first).days + 1)]
    daily_metrics = {s['supplier_no']: {row['date']: row['metrics'] for row in s['daily']}
                     for s in score['suppliers']}
    if not all(daily_metrics[code].get(day, {}).get(metric, {}).get('status') == 'current'
               for code in daily_metrics for day in days for metric in METRICS):
        return response
    try:
        details = _read_details(data_dir, days, end, refresh=registry)
    except ReportPending:
        return response
    if not all(details[day, metric]['result_id'] in daily_metrics[code][day][metric]['source_result_ids']
               for code in daily_metrics for day in days for metric in METRICS):
        return response
    try:
        feedback_rows = _weekly_feedback_rows(data_dir, feedback, score['suppliers']) if weekly else {}
    except ReportPending as exc:
        return dict(response, reason=str(exc))
    groups = _current_group_codes(data_dir, snapshot)
    for supplier in score['suppliers']:
        code = supplier['supplier_no']
        if weekly:
            week = next((row for row in supplier['weeks'] if row['week_start'] == response['start']), None)
            if not week or any(week['metrics'][metric]['status'] != 'current' for metric in METRICS):
                return dict(response, suppliers=[])
            response['suppliers'].append(_weekly_supplier(supplier, week, days, details, feedback_rows.get(code, [])))
        else:
            response['suppliers'].append(_daily_supplier(supplier, days[0], daily_metrics[code][days[0]], details))
    for report in response['suppliers']:
        report['group_code'] = groups.get(report['supplier_no'], '')
    response.update(status='ready', reason='')
    response['version'] = sha256(encode(dict(report=response, scoring_rule=score['rule_version'],
        source_ids=[item['result_id'] for item in details.values()], feedback=feedback,
        shipping_refresh=registry['version'])).encode()).hexdigest()
    return response
