"""按供应商核对已保存的异常明细，只返回业务标识与计入证据。"""
from datetime import date, timedelta
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import StringIO
from pathlib import Path
from urllib.parse import quote
import csv
import json
import re
import sqlite3

from fastapi import HTTPException, Query
from fastapi.responses import Response
import pyarrow as pa
from pyarrow import compute, parquet

from .assessment_rules import MINIMUM_BATCH_REASON, merchant_reason, minimum_batch_shortage
from .automation import shanghai_clock
from .lan_snapshot import _read_connection
from .pickup_history import apply_pickup_supplement, confirmed_pickup, _verify
from .p0_supplements import apply_supplement
from .presentation import FIRST_DAY, bounds
from .refund import MERCHANT
from .score_facts import METRIC_RULE_VERSIONS, OFFSETS, _path, _readonly, fact_rule_version
from .shortage_revocations import in_window, read_shortage_revocations, revoked_shortage
from .score_monthly import START as MONTHLY_START
from .scoring_policy import START
from .score_monthly import LEGACY_SHORTAGE_VERSION, ScoreMonthlyManager
from .storage import encode
from .supplier_directory import load_directory
from .timeliness import DAILY_ORDER_RULE_PARAMS, confirmed_daily_shipping, daily_order_rule_sql, parse_time, select_daily_timeliness


METRICS = {'shortage': '缺品SKU', 'batch': '起批异常SKU', 'late': '未准时订单', 'refund': '商责退款',
           'procurement': '采购来源异常'}
ROLES = {'shortage': ('web_shortage', 'batch_shortage'), 'batch': ('batch_shortage',),
         'late': ('timeliness_orders',), 'refund': ('refund_orders',), 'procurement': ('procurement_exceptions',)}
SOURCE_METRICS = {'shortage': 'shortage', 'batch': 'shortage', 'late': 'timeliness', 'refund': 'refund', 'procurement': 'procurement'}
EXTRA_HEADERS = {'shortage': ['异常原因'], 'batch': ['异常原因'],
                 'late': ['渠道', '渠道订单编号', '支付时间', '发货时间', '揽收时间', '判定时间', '时效判定'],
                 'refund': ['渠道', '渠道订单编号', '支付时间', '成功退款发起时间', '商责退款金额（元）', '商责关键词'],
                 'procurement': ['采购渠道', '渠道订单编号', '是否纳入净额', '异常原因']}
SHORTAGE_COLUMNS = {'牵牛花sku', '计划状态说明', '二级分类', '货源异常分类'}
LATE_COLUMNS = {'mtSku', '采购渠道', '渠道订单编号', '支付时间', '发货时间', '揽收时间', '备注状态', '时效依据', '发货判定时间'}
REFUND_COLUMNS = {'mtSku', '采购渠道', '渠道订单编号', 'paid_at', 'earliest_success_initiated_at', 'denominator',
                  'keyword', 'merchant', 'selected', 'valid_denominator'}
PROCUREMENT_COLUMNS = {'sku', 'channel', 'order_no', 'included', 'issues'}
PROCUREMENT_REASONS = {'退款数组错位', '成功退款缺编号或金额', '同SKU退款编号冲突', '商品金额字段异常', '负净额，保留源值'}
KNOWN_SHORTAGE_REASONS = {'库存不足', 'SKU信息不存在', '起批量不为1', '强凑过高', '店铺关闭'}
LATE_STATUSES = {'超时发货': '超过48小时', '延迟未发': '无有效时效时间', '超时揽收': '超过48小时', '超48H未揽收': '无有效时效时间'}
TIMELY_STATUSES = {'准时发货', '准时揽收'}
PAGE_SIZE = 50


def shortage_evidence(row, role):
    text = str(row.get('计划状态说明') or '')
    category = str(row.get('货源异常分类') or row.get('二级分类') or '')
    if '强凑过高' in text or '强凑过高' in category:
        return '强凑过高', False
    if minimum_batch_shortage(text) or category.strip() == MINIMUM_BATCH_REASON:
        return MINIMUM_BATCH_REASON, False
    if role == 'batch_shortage':
        return '起批异常', False
    if 'sku信息不存在' in text.casefold() or category.casefold() == '货源异常--sku不存在':
        return 'SKU信息不存在', True
    if any(term in text for term in ('库存不足', '该商品仅剩')) or category.casefold() == '货源异常--库存不足':
        return '库存不足', True
    category = str(row.get('二级分类') or '')
    return category if category in KNOWN_SHORTAGE_REASONS else '已保存缺品异常', False


def _timestamp(value):
    stamp = parse_time(value)
    return stamp.isoformat(sep=' ') if stamp else ''


def _identifier(value):
    value = str(value or '').strip()
    return value if re.fullmatch(r'[A-Za-z0-9_+=@.-]{1,128}', value) else ''


def _money(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError('明细金额待核查') from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError('明细金额待核查')
    return amount


EMPTY_DETAIL_COLUMNS = {
    'refund_orders': {'business_date'},
    'procurement_exceptions': {'business_date', 'supplier', 'owner', 'identity', 'supplier_no',
                               'p0', 'amount', 'original_amount', 'successful_refund', 'included'},
}


def _selected(path, columns, required, supplier, p0, *, role=None):
    with parquet.ParquetFile(path) as file:
        names = set(file.schema_arrow.names)
        required = required | {'supplier_no', 'identity'} | ({'p0'} if p0 else set())
        if not required <= names:
            if not file.metadata.num_rows and names == EMPTY_DETAIL_COLUMNS.get(role):
                return
            raise ValueError('缺少供应商筛选或异常判定字段')
        for batch in file.iter_batches(columns=sorted((columns | required) & names), batch_size=32768):
            numbers = batch.column('supplier_no').cast(pa.string())
            mask = compute.and_(compute.equal(compute.utf8_trim_whitespace(numbers), supplier),
                                compute.equal(batch.column('identity'), 'partner'))
            if p0:
                mask = compute.and_(mask, compute.equal(batch.column('p0'), True))
            yield from batch.filter(mask).to_pylist()


def collect_rows(details, metric, scope, supplier, p0=False, saved_summary=None, *,
                 legacy_monthly_shortage=False, revocations=()):
    roles = ROLES[metric]
    if metric == 'shortage' and scope == 'daily':
        roles = ('web_shortage','web_supply') if saved_summary is not None else ('web_shortage',)
    if any(not details.get(role) for role in roles):
        raise ValueError('缺少已保存异常明细')
    rows, shortage = [], {}
    amount = Decimal(0)
    # 原结果按名称、负责人分组；有别名时先逐组对账，页面再按同一业务编号去重SKU。
    groups = [row for row in saved_summary or [] if row.get('identity') == 'partner'
              and str(row.get('supplier_no') or '').strip() == supplier and bool(row.get('p0')) == p0]
    by_alias = len(groups) > 1
    alias_columns = {'supplier','owner'} if by_alias else set()
    def group(row):
        return (row.get('supplier') or '', row.get('owner') or '') if by_alias else None
    totals = defaultdict(lambda: [set(), set()] if metric == 'shortage' else [Decimal(0), Decimal(0)])
    for role in roles:
        path = Path(details[role])
        if metric in ('shortage', 'batch'):
            required = {'牵牛花sku'} | ({'计划状态说明'} if scope == 'score' else set())
            if scope == 'monthly':
                required.add('二级分类')
            for row in _selected(path, SHORTAGE_COLUMNS, required | alias_columns, supplier, p0):
                sku = _identifier(row['牵牛花sku'])
                if role == 'web_supply':
                    if not sku:
                        raise ValueError('计入供给的SKU异常，待核查')
                    totals[group(row)][1].add(sku)
                    continue
                reason, is_merchant = shortage_evidence(row, role)
                if scope == 'score' and not is_merchant:
                    continue
                if scope == 'monthly':
                    reason = row['二级分类']
                    if not merchant_reason(reason) and not (legacy_monthly_shortage and reason == MINIMUM_BATCH_REASON):
                        continue
                if revoked_shortage(revocations, row):
                    continue
                if not sku:
                    raise ValueError('计入缺品的SKU异常，待核查')
                if saved_summary is not None:
                    totals[group(row)][0].add(sku)
                shortage.setdefault(sku, set()).add(reason)
        elif metric == 'late':
            required = {'mtSku', '采购渠道', '渠道订单编号', '备注状态'}
            for row in _selected(path, LATE_COLUMNS, required | alias_columns, supplier, p0):
                status = row['备注状态']
                if saved_summary is not None:
                    totals[group(row)][1] += 1
                if status in TIMELY_STATUSES:
                    if saved_summary is not None:
                        totals[group(row)][0] += 1
                    continue
                if status not in LATE_STATUSES:
                    raise ValueError('时效判定待核查')
                sku, order = (_identifier(row[key]) for key in ('mtSku', '渠道订单编号'))
                if not sku or not order:
                    raise ValueError('计入未准时的订单或SKU异常，待核查')
                channel = str(row['采购渠道']).strip().upper()
                event = '发货时间' if row.get('时效依据') == '48H发货' else '揽收时间'
                effective = _timestamp(row.get('发货判定时间') or row.get(event)) if LATE_STATUSES[status] == '超过48小时' else ''
                rows.append([sku, channel if channel in {'1688', 'PDD'} else '', order,
                             _timestamp(row.get('支付时间')), _timestamp(row.get('发货时间')),
                             _timestamp(row.get('揽收时间')), effective, LATE_STATUSES[status]])
        elif metric == 'refund':
            required = {'mtSku', '采购渠道', '渠道订单编号', 'merchant', 'selected', 'valid_denominator'}
            if saved_summary is not None:
                required.add('denominator')
            for row in _selected(path, REFUND_COLUMNS, required | alias_columns, supplier, p0, role=role):
                if row['selected'] is not True or row['valid_denominator'] is not True:
                    continue
                merchant = _money(row['merchant'])
                if saved_summary is not None:
                    totals[group(row)][0] += merchant
                    totals[group(row)][1] += _money(row['denominator'])
                if not merchant:
                    continue
                sku, order = (_identifier(row[key]) for key in ('mtSku', '渠道订单编号'))
                if not sku:
                    raise ValueError('计入商责退款的SKU异常，待核查')
                channel = str(row['采购渠道']).strip().upper()
                keyword = row.get('keyword')
                rows.append([sku, channel if channel in {'1688', 'PDD'} else '', order,
                             _timestamp(row.get('paid_at')), _timestamp(row.get('earliest_success_initiated_at')),
                             format(merchant, 'f'), keyword if keyword in MERCHANT else ''])
                amount += merchant
        else:
            for row in _selected(path, PROCUREMENT_COLUMNS, PROCUREMENT_COLUMNS, supplier, p0, role=role):
                sku, order = (_identifier(row[key]) for key in ('sku', 'order_no'))
                if not sku:
                    raise ValueError('采购异常记录的SKU待核查')
                reasons = {reason if reason in PROCUREMENT_REASONS else '副本字段冲突' if reason.startswith('副本字段冲突：')
                           else '已保存采购异常' for reason in str(row['issues'] or '').split('；')}
                rows.append([sku, {'web':'网采', 'local':'地采'}.get(row['channel'], ''), order,
                             '是' if row['included'] else '否', '、'.join(sorted(reasons))])
    if saved_summary is not None:
        expected = defaultdict(lambda: [Decimal(0), Decimal(0)])
        for row in groups:
            entry = expected[group(row)]
            for i, field in enumerate(('numerator', 'denominator')):
                entry[i] += _money(row[field])
        for key in set(totals) | set(expected):
            actual = [len(v) if isinstance(v, set) else v for v in totals[key]]
            if actual != expected[key]:
                raise ValueError('日报明细与已保存指标分子分母不一致')
    if shortage:
        rows = [[sku, '、'.join(sorted(reasons))] for sku, reasons in shortage.items()]
    return sorted(rows), amount if metric == 'refund' else Decimal(len(rows))


def _day_strings(first, last):
    return [(first + timedelta(days=i)).isoformat() for i in range((last-first).days+1)]


def _saved_results(database, metric, dates, identities, board_days):
    if not database.is_file() or not dates:
        return {}
    parameters = ','.join('?' for _ in dates)
    order = 'revision DESC'
    order_params = ()
    if metric == 'timeliness':
        order = f'CASE WHEN {daily_order_rule_sql()} THEN 1 ELSE 0 END DESC, revision ASC'
        order_params = DAILY_ORDER_RULE_PARAMS
    if metric == 'refund':
        from .refund import REFUND_CUTOVER_PAYMENT, REFUND_ENGINE_VERSION
        order = ("CASE WHEN business_date>=? THEN CASE WHEN rule_version=? "
                 "AND json_extract(data,'$.provenance.observation_date')=date(business_date,'+30 days') "
                 "THEN 2 ELSE 1 END ELSE 0 END DESC, "
                 "CASE WHEN business_date>=? THEN revision ELSE -revision END")
        order_params = (REFUND_CUTOVER_PAYMENT, REFUND_ENGINE_VERSION, REFUND_CUTOVER_PAYMENT)
    with _read_connection(database) as db:
        rows = db.execute(f'''SELECT id,business_date,revision,data,p0_version FROM results
            WHERE metric=? AND business_date IN ({parameters}) ORDER BY {order}''',
            (metric, *dates, *order_params)).fetchall()
    output = {}
    for row in rows:
        business = row['business_date']
        wanted = identities.get(business)
        if business in output or wanted is not None and wanted != row['id']:
            continue
        base = json.loads(row['data'])
        data = select_daily_timeliness(base, database.parent, row['id']) if metric == 'timeliness' else base
        result = apply_supplement(data, database.parent, row['id'])
        pro = result.get('provenance', {})
        observed = pro.get('observation_date') or result.get('observation_date') or pro.get('snapshot_date')
        if business in board_days and observed and observed != board_days[business]:
            continue
        output[business] = dict(row, data=result, unprojected=data)
    return output


def _facts(data_dir, first, last, metric, revocations=()):
    from contextlib import closing
    if metric not in METRIC_RULE_VERSIONS:
        return {}
    path = _path(data_dir).with_name('facts.read.sqlite3')
    if not path.is_file():
        return {}
    with closing(_readonly(path)) as db:
        batches = db.execute('''SELECT * FROM batches WHERE metric=?
            AND assessment_date BETWEEN ? AND ?''', (metric, first, last)).fetchall()
    from .weekly_shipping import effective_batch, read_refresh
    state = read_refresh(data_dir)
    return {r['assessment_date']: effective_batch(dict(r), state) for r in batches
            if r['rule_version'] == fact_rule_version(metric, r['business_date'], revocations)}


def _known_suppliers(data_dir, snapshot, results):
    directory = load_directory(data_dir)
    members = directory.members() if directory is not None else []
    published = [*((snapshot or {}).get('suppliers') or []),
                 *((snapshot or {}).get('supplier_assessment') or {}).get('suppliers', [])]
    rows = [*members, *published]
    for result in results.values():
        rows.extend(row for row in result['data'].get('supplier_rows', []) if row.get('identity') == 'partner')
    allowed = {m['supplier_no'] for m in members} if directory is not None else None
    if snapshot is not None:
        published_numbers = {r['supplier_no'] for r in published if r.get('supplier_no')}
        allowed = published_numbers if allowed is None else allowed & published_numbers
    names = {}
    for row in rows:
        no = _identifier(row.get('supplier_no'))
        if no and (allowed is None or no in allowed):
            names.setdefault(no, set()).update(str(v).strip().casefold() for v in
                                                (row.get('supplier'), row.get('supplier_name')) if v)
    return names


def _supplier(query, names):
    query = query.strip().casefold()
    exact = {no for no, aliases in names.items() if no.casefold() == query}
    matching = exact or {no for no, aliases in names.items() if query in aliases}
    if len(matching) != 1:
        raise ValueError('请输入完整供应商名称或业务编号；同名供应商请使用业务编号')
    return matching.pop()


def _proof_details(result, proofs):
    for body in (result['data'], result['unprojected']):
        details = body.get('details', {})
        try:
            if not proofs:
                break
            for proof in proofs:
                _verify(dict(proof, path=details[proof['role']]))
            return details
        except (OSError, ValueError, KeyError):
            continue
    raise ValueError('已保存明细与积分批次留证不一致')


def _metric_amount(row, metric):
    if row is None:
        return Decimal(0)
    n = _money(row['numerator'])
    return _money(row['denominator']) - n if metric == 'late' else n


def _version(result):
    pro = result['data'].get('provenance', {})
    return [result['id'], pro.get('pickup_candidate_id'), pro.get('p0_version') or result.get('p0_version')]


def _monthly_refs(data_dir, first, last, metric, month, expected_version):
    if month != first[:7] or month != last[:7]:
        raise ValueError('月度明细须选择同一考核月')
    manager = ScoreMonthlyManager(data_dir)
    report = manager.latest(month) or manager.latest_status(month)
    if expected_version and expected_version != (report or {}).get('result_sha256'):
        raise HTTPException(409, '月度重算版本已变化，请刷新看板后再查询')
    source_metric = SOURCE_METRICS[metric]
    block = (report or {}).get('sources', {}).get('metrics', {}).get(source_metric, {})
    if not report or not re.fullmatch(r'\d{8}-[0-9a-f]{32}', str(report.get('run_id', ''))):
        return {}
    run = manager.folder / month / report['run_id'] / source_metric
    business_days = {row['business_date']: row['rows'] for row in block.get('days', [])}
    return {business: dict(rows=rows, manifest=run / business / '原始重算摘要.json',
                           revision=report['run_id'], fingerprint=report['result_sha256'], rule_version=report['version'])
            for business, rows in business_days.items() if re.fullmatch(r'\d{4}-\d{2}-\d{2}', business)}


def query_details(data_dir, supplier, metric, first, last, scope, p0=False, snapshot=None, month=None,
                  page_versions=None, monthly_version=None):
    a, b = bounds(first, last)
    if metric not in METRICS or scope not in {'daily', 'score', 'monthly'} or metric in {'batch','procurement'} and scope != 'daily':
        raise ValueError('异常指标或查询范围无效')
    if p0 and (scope != 'daily' or metric == 'refund'):
        raise ValueError('该指标不提供P0异常筛选')
    if b > shanghai_clock().date() or scope == 'score' and a < START or scope == 'monthly' and a < MONTHLY_START:
        raise ValueError('异常查询日期超出已到看板日或指标启用范围')
    boards = _day_strings(a, b)
    offset = 30 if metric == 'refund' else OFFSETS['shortage' if metric in {'batch','procurement'} else metric]
    businesses = _day_strings(a-timedelta(days=offset), b-timedelta(days=offset))
    if scope == 'score' and snapshot is not None:
        from .weekly_shipping import read_refresh
        seen = snapshot.get('supplier_assessment',{}).get('shipping_refresh',{}).get('version','')
        if seen != read_refresh(data_dir)['version']:
            raise HTTPException(409, '发货回刷正在发布，请刷新后重试')
    revocations = read_shortage_revocations(data_dir) if metric == 'shortage' and scope != 'daily' else []
    facts = _facts(data_dir, first, last, metric, revocations) if scope == 'score' else {}
    if scope == 'monthly' and snapshot is not None:
        published_report = next((r for r in snapshot.get('supplier_assessment', {}).get('monthly_reports', []) if r['month']==month), None)
        published_version = (published_report or {}).get('result_version')
        if not published_version or monthly_version and monthly_version != published_version:
            raise HTTPException(409, '月度发布版本已变化，请刷新看板后再查询')
        monthly_version = published_version
    monthly = _monthly_refs(data_dir, first, last, metric, month, monthly_version) if scope == 'monthly' else {}
    published = None if snapshot is None else {r['date']: r for r in snapshot.get('days', [])
                                               if r.get('metric') == SOURCE_METRICS[metric] and r.get('date') in businesses
                                               and r.get('dashboard_date') in boards}
    ids = {r['business_date']: r['result_id'] for r in facts.values()}
    displayed = dict(zip(businesses, boards))
    if scope == 'daily' and page_versions is not None:
        ids.update({business: page_versions[board][0] for business, board in displayed.items() if page_versions.get(board)})
    if scope == 'daily' and published is not None:
        ids = {business: row['result_id'] for business, row in published.items() if row.get('result_id')}
    stored_dates = businesses if published is None or scope != 'daily' else list(ids)
    storage_metric = SOURCE_METRICS[metric]
    check_days = displayed if scope == 'daily' and published is None else {}
    results = _saved_results(data_dir / 'results.sqlite3', storage_metric, stored_dates, ids, check_days)
    names = _known_suppliers(data_dir, snapshot, results)
    for entry in monthly.values():
        for row in entry['rows']:
            if row.get('supplier_no') in names and row.get('supplier'):
                names[row['supplier_no']].add(str(row['supplier']).strip().casefold())
    no = _supplier(supplier, names)
    if scope == 'monthly' and snapshot is not None and not any(r.get('supplier_no') == no for r in published_report['rows']):
        raise HTTPException(409, '该供应商尚未出现在当前发布月报，请刷新看板后再查询')
    score_days = None
    if snapshot is not None and scope == 'score':
        visible = next((r for r in snapshot.get('supplier_assessment', {}).get('suppliers', []) if r['supplier_no']==no), None)
        if visible is None:
            raise HTTPException(409, '该供应商尚未出现在当前发布快照，请刷新看板后再查询')
        score_days = {r['date']: r.get('metrics', {}).get(metric, {}) for r in visible.get('daily', [])}
    rows, sources, stamps = [], [], []
    for board, business in zip(boards, businesses):
        source = dict(day=board, business_date=business, status='pending', source='', count=None)
        sources.append(source)
        if scope == 'daily' and board < FIRST_DAY:
            continue
        result = results.get(business)
        fact = facts.get(board)
        monthly_ref = monthly.get(business)
        try:
            if scope == 'monthly':
                if not monthly_ref:
                    continue
                data = json.loads(monthly_ref['manifest'].read_text(encoding='utf-8'))
                if data.get('business_date') != business or metric == 'late' and not confirmed_pickup(data):
                    continue
                details = data['details']
                expected = next((r for r in monthly_ref['rows'] if r.get('supplier_no') == no), None)
                source_id = monthly_ref['revision']
                version = monthly_ref['fingerprint']
            elif result:
                data = result['data']
                if data.get('business_date') != business or metric == 'late' and not (confirmed_daily_shipping(data) or confirmed_pickup(data)):
                    continue
                source_id, pickup_id, p0_id = _version(result)
                version = (source_id, pickup_id, p0_id)
                if scope == 'score':
                    if not fact or fact['business_date'] != business or fact['result_id'] != source_id:
                        continue
                    expected = next((r for r in json.loads(fact['rows_json']) if r.get('supplier_no') == no), None)
                    if score_days is not None:
                        visible = score_days.get(board, {})
                        if (visible.get('status') != 'current' or source_id not in visible.get('source_result_ids', [])
                                or business not in visible.get('business_dates', [])):
                            continue
                        if any(_money(visible[k]) != _money(expected[k] if expected is not None else 0)
                               for k in ('numerator', 'denominator')):
                            raise ValueError('公开快照与积分事实的分子分母不一致')
                    if fact.get('refreshed_detail'):
                        proof, = json.loads(fact['proofs'])
                        _verify(dict(proof, path=fact['refreshed_detail']))
                        details = {'timeliness_orders': fact['refreshed_detail']}
                    else:
                        details = _proof_details(result, json.loads(fact['proofs']))
                    version = fact['fingerprint']
                else:
                    if p0 and not p0_id:
                        continue
                    if published is not None and published[business].get('detail_version', []) != list(version):
                        continue
                    if page_versions is not None and board in page_versions and page_versions[board] != list(version):
                        continue
                    details = data['details']
                    expected = None
            else:
                continue
            summary = (data.get('supplier_rows') or []) if scope == 'daily' and metric in {'shortage','late','refund'} else None
            selected, amount = collect_rows(details, metric, scope, no, p0, summary,
                legacy_monthly_shortage=bool(monthly_ref and monthly_ref['rule_version'] == LEGACY_SHORTAGE_VERSION),
                revocations=in_window(revocations, business, business))
            if scope != 'daily' and amount != _metric_amount(expected, metric):
                raise ValueError('异常明细与已保存指标计数或金额不符')
            if scope == 'score' and expected is not None and {r[0] for r in selected} != set(expected['skus']):
                raise ValueError('异常SKU与已保存积分事实不符')
            rows.extend([board, business, no, *row, source_id] for row in selected)
            source.update(status='ready', source=source_id, count=len(selected))
            stamps.append([board, version])
        except (OSError, ValueError, KeyError, TypeError, pa.ArrowException):
            source['issue'] = '明细缺失或与已保存指标不一致，待核查'
    headers = ['看板日期' if scope == 'daily' else '考核日期', '业务日期', '供应商业务编号', 'SKU',
               *EXTRA_HEADERS[metric], '结果版本']
    stamp = sha256(encode(dict(supplier=no, metric=metric, scope=scope, p0=p0, sources=sources, stamps=stamps, rows=rows)).encode()).hexdigest()
    return dict(headers=headers, rows=rows, sources=sources, total=len(rows), stamp=stamp, supplier_no=no)


def _csv_cell(value):
    value = '' if value is None else str(value)
    if re.search(r'^[\s\ufeff]*[=+\-@]|^[\t\r\n]|^0\d+|^\d{16,}$', value):
        return "'" + value
    return value


def _csv(result, metric):
    output = StringIO(newline='')
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow([*result['headers'], '来源状态'])
    for row in result['rows']:
        writer.writerow([*map(_csv_cell, row), '已保存采购异常' if metric == 'procurement' else '已计入指标'])
    for source in result['sources']:
        if not source['count']:
            status = '待处理：' + source.get('issue', '无对应保存结果或补算版本') if source['status'] == 'pending' else '来源齐备，无异常'
            writer.writerow([source['day'], source['business_date'], _csv_cell(result['supplier_no']),
                             *([''] * (len(result['headers'])-4)), _csv_cell(source['source']), status])
    return output.getvalue()


def _page_versions(raw):
    versions = json.loads(raw)
    if not isinstance(versions, dict) or len(versions)>62:
        raise ValueError('导出所选结果版本无效')
    for key, value in versions.items():
        date.fromisoformat(key)
        if value is not None and (not isinstance(value, list) or len(value)!=3 or not value[0]
                                 or any(item is not None and _identifier(item)!=item for item in value)):
            raise ValueError('导出所选结果版本无效')
    return versions


def install_abnormal_details(app, data_dir, publisher=None):
    @app.get('/api/abnormal-details')
    def abnormal_details(supplier: str = Query(min_length=1, max_length=128), metric: str = 'shortage',
                         start: str = '', end: str = '', scope: str = 'daily', p0: bool = False,
                         page: int = Query(1, ge=1, le=100000), format: str = 'json',
                         stamp: str = '', publication: str = '', month: str | None = None,
                         versions: str = Query('', max_length=8000), monthly_version: str = Query('', max_length=64)):
        if format not in {'json', 'csv'}:
            raise HTTPException(400, '异常明细导出格式无效')
        if publisher and versions:
            raise HTTPException(400, '内网异常明细使用看板发布版本')
        try:
            if publisher:
                try:
                    snapshot = publisher.view(publication)
                    if not publication or publication != snapshot.get('publication_version'):
                        raise ValueError('发布版本无效')
                except (OSError, ValueError):
                    raise HTTPException(409, '发布版本已更新，请刷新看板后再查询') from None
            else:
                snapshot = None
            result = query_details(Path(data_dir), supplier, metric, start, end, scope, p0=p0, snapshot=snapshot,
                                   month=month, page_versions=_page_versions(versions) if versions else None,
                                   monthly_version=monthly_version)
        except (OSError, sqlite3.Error, KeyError, TypeError):
            raise HTTPException(503, '异常明细来源暂时无法读取，请稍后重试') from None
        except ValueError as exc:
            if str(exc).startswith(('请输入', '查询范围', '异常指标', '异常查询日期', '该指标', '月度明细', '导出所选')):
                raise HTTPException(400, str(exc)) from None
            raise HTTPException(400, '请核对明细日期及所选来源') from None
        if stamp and stamp != result['stamp']:
            raise HTTPException(409, '异常明细来源已变化，请重新查询后再继续')
        if format == 'csv':
            name = quote(f'{METRICS[metric]}_{result["supplier_no"]}_{start}_{end}.csv')
            return Response(_csv(result, metric), media_type='text/csv; charset=utf-8',
                            headers={'Content-Disposition': f"attachment; filename*=UTF-8''{name}"})
        result.update(page=page, page_size=PAGE_SIZE, rows=result['rows'][(page-1)*PAGE_SIZE:page*PAGE_SIZE])
        return result
