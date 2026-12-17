"""固定七日名单的月订单观察对比；十日对照不是自动真值。

compare_month_orders 只接受内存中的 JSON 候选，不访问文件或修改输入。
候选增加 observation_date；可增加 order_rows（channel/order_no/sku/supplier_no）。
大分区应独立调用 compare_order_partitions，再将返回值并入对比结果。
"""
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

VERSION = 'monthly-comparison-20261102.1'
METRICS = ('timeliness.numerator', 'timeliness.denominator', 'timeliness.rate',
           'procurement.amount', 'refund.numerator', 'refund.denominator', 'refund.rate',
           'late_sku_count', 'merchant_refund_sku_count', 'untimely_net_amount')


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))
    except (TypeError, ValueError) as exc:
        raise ValueError('对比输入须为有限数值的JSON数据') from exc


def _number(value, *, signed=False):
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError('指标数值无效') from exc
    if isinstance(value, bool) or not result.is_finite() or (result < 0 and not signed):
        raise ValueError('指标须为非负有限数值')
    return result


def _delta(a, b, *, signed=False):
    x, y = _number(a,signed=signed), _number(b,signed=signed)
    return None if x is None or y is None else str(y - x)


def _engines(candidate):
    result = {}
    for item in candidate.get('engine_sources', []):
        name = Path(item['path']).name
        if not item.get('sha256') or name in result:
            raise ValueError('引擎来源缺少签名或文件重复')
        result[name] = item['sha256']
    if not result or 'assessment_rules.py' not in result:
        raise ValueError('须锁定引擎和考核规则签名')
    return result


def _observation(candidate):
    observed = candidate.get('observation_date')
    dates = {r['observation_date'] for metric, records in candidate.get('daily_contributions', {}).items()
             if metric != 'refund' for r in records}
    if not observed and len(dates) == 1:
        observed = next(iter(dates))
    if dates and dates != {observed}:
        raise ValueError('候选内观察日期不一致')
    return observed


def _rows(candidate):
    rows = {}
    for row in candidate.get('supplier_rows', []):
        no = row.get('supplier_no')
        if not isinstance(no, str) or not no or type(row.get('p0')) is not bool:
            raise ValueError('供应商业务编号或P0标记无效')
        key = (no, row['p0'])
        if key in rows:
            raise ValueError('供应商主体及P0行重复')
        rows[key] = row
        for field in METRICS:
            _number(_field(row, field),signed=field=='procurement.amount')
    return rows


def _field(row, key):
    if '.' in key:
        group, field = key.split('.')
        return row.get(group, {}).get(field)
    return row.get(key)


def _fine(candidate, row, metric):
    status = candidate.get('metric_statuses', {}).get(metric, {})
    ready = status.get('complete', candidate.get('metrics_complete', candidate.get('complete', False))) is True
    if not ready:
        return '待核查', None
    fact = row.get(metric, {})
    numerator, denominator = _number(fact.get('numerator')), _number(fact.get('denominator'))
    if numerator is None or denominator is None:
        return '待核查', None
    if metric == 'refund':
        return '商责退款额×10%', str((numerator * Decimal('.1')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))
    if denominator == 0:
        return ('无业务免考', '0.00') if numerator == 0 else ('待核查', None)
    if numerator > denominator:
        raise ValueError('准时分子超过分母')
    if numerator / denominator >= Decimal('.995'):
        return '免罚', '0.00'
    amount = _number(row.get('untimely_net_amount'))
    return '未准时净额×10%', None if amount is None else str((amount * Decimal('.1')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP))


def _cohort_impact(primary, comparison, first_date, tenth_date):
    if primary is None and comparison is None:
        return dict(complete=False, added=[], removed=[], changed=[], alias_changes=[], affects_order_comparison=False,
                    notice='未提供两日原始名单，名单影响待核查')
    if primary is None or comparison is None:
        raise ValueError('名单影响须同时提供七日和十日名单')
    if primary.get('snapshot_date') != first_date or comparison.get('snapshot_date') != tenth_date:
        raise ValueError('名单观察日期与七日/十日不一致')
    def members(snapshot):
        result = {}
        for row in snapshot.get('cohort', []):
            no = row.get('supplier_no')
            if not isinstance(no, str) or not no or no in result:
                raise ValueError('名单业务编号缺失或重复')
            result[no] = row
        return result
    a, b = members(primary), members(comparison)
    aliases_a, aliases_b = primary.get('aliases', {}), comparison.get('aliases', {})
    return dict(complete=True, added=[deepcopy(b[k]) for k in sorted(b.keys()-a.keys())],
                removed=[deepcopy(a[k]) for k in sorted(a.keys()-b.keys())],
                changed=[dict(supplier_no=k, primary=deepcopy(a[k]), comparison=deepcopy(b[k])) for k in sorted(a.keys() & b.keys()) if a[k] != b[k]],
                alias_changes=[dict(alias=k, primary=aliases_a.get(k), comparison=aliases_b.get(k)) for k in sorted(aliases_a.keys() | aliases_b.keys()) if aliases_a.get(k) != aliases_b.get(k)],
                affects_order_comparison=False, notice='十日名单仅单列名单影响，订单对比固定七日名单')


def _canonical_order(row):
    return {k: v for k, v in row.items() if not k.startswith('_source') and k not in {'ordinal', 'source_path', 'source_row', 'source_sheet'}}


def _order_groups(rows):
    groups = defaultdict(list)
    for row in rows:
        if not all(str(row.get(k, '')).strip() for k in ('channel', 'order_no', 'sku')):
            raise ValueError('订单差异缺少渠道、订单号或SKU')
        key = tuple(str(row[k]).strip() for k in ('channel', 'order_no', 'sku'))
        groups[key].append(_canonical_order(row))
    return groups


def _group_difference(key, a, b):
    aa, bb = Counter(map(_json, a)), Counter(map(_json, b))
    if aa == bb:
        return None
    fields = sorted({k for row in a+b for k in row})
    changed = [k for k in fields if Counter(_json(row.get(k)) for row in a) != Counter(_json(row.get(k)) for row in b)]
    return dict(channel=key[0], order_no=key[1], sku=key[2],
                change='新增' if not a else '移除' if not b else '变化', changed_fields=changed,
                primary_count=len(a), comparison_count=len(b), primary=deepcopy(a), comparison=deepcopy(b))


def compare_month_orders(primary, comparison, *, primary_cohort=None, comparison_cohort=None):
    """返回可JSON序列化对比证据；缺明细/名单明确标为未齐备，不核准、不入账。"""
    _json(primary); _json(comparison)
    for field in ('month', 'version'):
        if not primary.get(field) or primary.get(field) != comparison.get(field):
            raise ValueError('业务月份或月计算引擎版本不一致')
    try:
        start = date.fromisoformat(primary['month'] + '-01')
        following = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    except ValueError as exc:
        raise ValueError('业务月份无效') from exc
    seven, ten = ((following + timedelta(days=d)).isoformat() for d in (6, 9))
    if _observation(primary) != seven or _observation(comparison) != ten:
        raise ValueError('须比较次月七日正式和十日对照观察批次')
    if not primary.get('cohort', {}).get('sha256') or primary['cohort']['sha256'] != comparison.get('cohort', {}).get('sha256'):
        raise ValueError('两个计算候选必须固定同一七日名单签名')
    for field in ('p0_version', 'p0_contents', 'p0_signature', 'rule_version'):
        if primary.get(field) != comparison.get(field):
            raise ValueError('P0或规则版本不一致')
    if set(primary.get('selected_metrics', [])) != set(comparison.get('selected_metrics', [])):
        raise ValueError('对比指标范围不一致')
    if _engines(primary) != _engines(comparison):
        raise ValueError('事实引擎或规则签名不一致')
    a, b = _rows(primary), _rows(comparison)
    if set(a) != set(b):
        raise ValueError('两个候选必须包含相同七日供应商及P0行，不能套入十日新主体')
    differences, fines = [], []
    for key in sorted(a):
        x, y = a[key], b[key]
        identity = dict(supplier_no=key[0], supplier=x.get('supplier'), owner=x.get('owner'), p0=key[1])
        differences.append(dict(**identity, metrics={field: dict(primary=_field(x, field), comparison=_field(y, field), delta=_delta(_field(x, field), _field(y, field),signed=field=='procurement.amount')) for field in METRICS}))
        if key[1]:
            continue
        fine = dict(**identity)
        for metric in ('timeliness', 'refund'):
            band_a, amount_a = _fine(primary, x, metric)
            band_b, amount_b = _fine(comparison, y, metric)
            fine[metric] = dict(primary_band=band_a, comparison_band=band_b, primary_amount=amount_a, comparison_amount=amount_b,
                                delta=_delta(amount_a, amount_b), band_changed=None if '待核查' in (band_a, band_b) else band_a != band_b)
        fines.append(fine)
    order_ready = 'order_rows' in primary and 'order_rows' in comparison
    orders = []
    if order_ready:
        ga, gb = _order_groups(primary['order_rows']), _order_groups(comparison['order_rows'])
        for key in sorted(ga.keys() | gb.keys()):
            diff = _group_difference(key, ga.get(key, []), gb.get(key, []))
            if diff:
                orders.append(diff)
    impact = _cohort_impact(primary_cohort, comparison_cohort, seven, ten)
    if primary_cohort is not None and {k[0] for k in a} != {r['supplier_no'] for r in primary_cohort['cohort']}:
        raise ValueError('七日名单主体与计算候选不一致')
    result = dict(version=VERSION, month=primary['month'], primary=deepcopy(primary), comparison=deepcopy(comparison),
                  supplier_differences=differences, penalty_changes=fines, order_sku_differences=orders,
                  order_diff_complete=order_ready, cohort_impact=impact, can_publish=False, points_posted=False,
                  comparison_is_truth=False, notice='固定七日名单、规则、P0及事实引擎；十日不是自动真值，罚款仅为候选，不自动核准或入账')
    _json(result)
    return result


def export_comparison(result, path):
    """原子导出独立XLSX证据文件，不改候选或正式库。"""
    target = Path(path).resolve()
    if target.suffix.lower() != '.xlsx':
        raise ValueError('对比导出须使用.xlsx扩展名')
    target.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook(write_only=True)
    def cell(value):
        if isinstance(value, (dict, list)):
            value = _json(value)
        if isinstance(value, str) and value.startswith(('=', '+', '-', '@')):
            return "'" + value
        return value
    def sheet(name, headers, rows):
        from openpyxl.cell import WriteOnlyCell
        headers = [*headers, '证据分段（同组依次拼接长字段）']
        ws = wb.create_sheet(name)
        ws.freeze_panes = 'A2'
        from openpyxl.utils import get_column_letter
        for i in range(1, len(headers)+1):
            ws.column_dimensions[get_column_letter(i)].width = 24 if i < len(headers) else 45
        styled = []
        for value in headers:
            c = WriteOnlyCell(ws, value=value)
            c.font = Font(bold=True, color='FFFFFF'); c.fill = PatternFill('solid', fgColor='285A75')
            styled.append(c)
        ws.append(styled)
        row_count = 1
        for row in rows:
            values = [cell(v) for v in row]
            pieces = max([1] + [(len(v)+29999)//30000 for v in values if isinstance(v, str)])
            for i in range(pieces):
                ws.append([cell(v[i*30000:(i+1)*30000]) if isinstance(v, str) and len(v)>30000 else v for v in values] + [f'{i+1}/{pieces}'])
                row_count += 1
        ws.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{row_count}'
        return ws
    sheet('说明', ['项目', '内容'], [('业务月', result['month']), ('口径', result['notice']), ('订单差异齐备', result['order_diff_complete']), ('名单影响齐备', result['cohort_impact']['complete']), ('十日自动真值', False), ('可自动发布', False)])
    sheet('供应商指标差异', ['供应商编号','名称','负责人','P0','指标','七日','十日','差值（十日减七日）'],
          ((r['supplier_no'],r.get('supplier'),r.get('owner'),r['p0'],k,v['primary'],v['comparison'],v['delta']) for r in result['supplier_differences'] for k,v in r['metrics'].items()))
    sheet('罚档变化', ['供应商编号','名称','指标','七日档位','十日档位','七日候选额','十日候选额','差额','是否变档'],
          ((r['supplier_no'],r.get('supplier'),k,v['primary_band'],v['comparison_band'],v['primary_amount'],v['comparison_amount'],v['delta'],v['band_changed']) for r in result['penalty_changes'] for k,v in r.items() if k in ('timeliness','refund')))
    role_labels = {'payment': '支付', 'local': '渠道下单', 'refund': '商责'}
    sheet('订单SKU差异', ['渠道','订单号','SKU','变化','变化字段','七日行数','十日行数','七日明细','十日明细','来源角色'],
          ((r['channel'],r['order_no'],r['sku'],r['change'],r['changed_fields'],r['primary_count'],r['comparison_count'],r['primary'],r['comparison'],role_labels.get(r.get('role'), r.get('role', '未标注'))) for r in _export_orders(result)))
    impact = result['cohort_impact']
    sheet('名单影响', ['影响类型','名单证据'], ((kind,row) for kind in ('added','removed','changed','alias_changes') for row in impact[kind]))
    evidence = []
    for label in ('primary','comparison'):
        for key,value in result[label].items():
            if key not in ('supplier_rows','order_rows'):
                # 每项单独存档，避免整份JSON超过Excel单元格长度上限。
                raw = _json(value)
                evidence.extend((label,key,i//30000+1,raw[i:i+30000]) for i in range(0,len(raw),30000))
    sheet('版本证据', ['版本','项目','分段','原始JSON证据'], evidence)
    with NamedTemporaryFile(suffix='.xlsx',dir=target.parent,delete=False) as f:
        temp = Path(f.name)
    try:
        wb.save(temp); temp.replace(target)
    finally:
        wb.close(); temp.unlink(missing_ok=True)
    return str(target)


def _export_orders(result):
    if result.get('order_diff_jsonl'):
        with Path(result['order_diff_jsonl']).open(encoding='utf-8') as stream:
            for line in stream:
                yield json.loads(line)
    else:
        yield from result['order_sku_differences']


def compare_order_partitions(primary_path, comparison_path, aliases, *, output_path=None, max_in_memory=1000, progress=None):
    """只读两个既有订单分区，用临时SQLite聚合业务行多重集。

    aliases 为七日冻结别名到业务编号映射；未归属行单列计数，不混入七日cohort。
    内存最多保留 max_in_memory 个差异组，超过后完整写JSONL（绝不截断）。
    同组相同业务行压缩为 row_count，保留重复次数。调用方负责使用已校验分区。
    progress 在开始读取、每五千行及每五百差异组提供日任务让路/停止检查点。
    """
    import sqlite3
    from contextlib import closing
    from tempfile import TemporaryDirectory
    from .shortage import match_key

    if isinstance(max_in_memory, bool) or not isinstance(max_in_memory, int) or max_in_memory < 0:
        raise ValueError('内存差异组上限须为非负整数')
    paths = [Path(primary_path).resolve(), Path(comparison_path).resolve()]
    target = Path(output_path).resolve() if output_path else None
    if target in paths:
        raise ValueError('差异文件不能覆盖订单分区')
    normalized = {}
    for alias, no in aliases.items():
        key = match_key(alias)
        if key in normalized and normalized[key] != no:
            raise ValueError('七日名单别名主体冲突')
        normalized[key] = no
    allowed = set(x for x in normalized.values() if x)
    excluded = dict(primary=0, comparison=0)
    fingerprints = [(p.stat().st_size, p.stat().st_mtime_ns) for p in paths]
    records = []; count = 0; stream = None; temp_output = None
    try:
        with TemporaryDirectory(prefix='monthly-order-compare-') as work:
            with closing(sqlite3.connect(str(Path(work)/'compare.sqlite3'))) as disk:
                disk.execute('PRAGMA temp_store=FILE')
                disk.execute('CREATE TABLE facts(side INTEGER,channel TEXT,order_no TEXT,sku TEXT,payload TEXT,n INTEGER,PRIMARY KEY(side,channel,order_no,sku,payload)) WITHOUT ROWID')
                for side, path in enumerate(paths):
                    if progress:progress('订单观察差异：准备读取分区')
                    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as source:
                        source.execute('BEGIN')
                        for ordinal, (payload,) in enumerate(source.execute('SELECT payload FROM order_rows ORDER BY ordinal'), 1):
                            if progress and ordinal % 5000 == 0:progress('订单观察差异：读取分区')
                            row = _canonical_order(json.loads(payload))
                            no = normalized.get(match_key(row.get('供应商名称', '')))
                            if no not in allowed:
                                excluded['primary' if side == 0 else 'comparison'] += 1
                                continue
                            row['supplier_no'] = no
                            key = tuple(str(row.get(k, '')).strip() for k in ('采购渠道', '渠道订单编号', 'mtSku'))
                            if not all(key):
                                raise ValueError('七日主体订单行缺渠道、订单号或SKU，差异须核查')
                            disk.execute('INSERT INTO facts VALUES (?,?,?,?,?,1) ON CONFLICT(side,channel,order_no,sku,payload) DO UPDATE SET n=n+1', (side, *key, _json(row)))
                    disk.commit()
                # 仅让发生多重集变化的订单SKU进入Python，不读取全量订单到内存。
                disk.execute('CREATE INDEX facts_by_key ON facts(channel,order_no,sku)')
                if progress:progress('订单观察差异：开始磁盘归并')
                query = '''SELECT DISTINCT channel,order_no,sku FROM (
                    SELECT channel,order_no,sku,payload,SUM(CASE WHEN side=0 THEN n ELSE -n END) AS delta
                    FROM facts GROUP BY channel,order_no,sku,payload HAVING delta<>0)
                    ORDER BY channel,order_no,sku'''
                for key in disk.execute(query):
                    sides = [[], []]; totals = [0, 0]
                    for side, payload, n in disk.execute('SELECT side,payload,n FROM facts WHERE channel=? AND order_no=? AND sku=? ORDER BY side,payload', key):
                        row = json.loads(payload); row['row_count'] = n
                        sides[side].append(row); totals[side] += n
                    fields = sorted({k for rows in sides for row in rows for k in row if k != 'row_count'})
                    changed = []
                    for field in fields:
                        values = []
                        for rows in sides:
                            counter = Counter()
                            for row in rows:counter[_json(row.get(field))] += row['row_count']
                            values.append(counter)
                        if values[0] != values[1]:changed.append(field)
                    record = dict(channel=key[0],order_no=key[1],sku=key[2],change='新增' if not totals[0] else '移除' if not totals[1] else '变化',
                                  changed_fields=changed,primary_count=totals[0],comparison_count=totals[1],primary=sides[0],comparison=sides[1])
                    count += 1
                    if progress and count % 500 == 0:progress('订单观察差异：归并差异')
                    if stream is None and (target is not None or count > max_in_memory):
                        if target is None:
                            with NamedTemporaryFile(suffix='.jsonl',prefix='月订单差异-',delete=False) as f:target=Path(f.name)
                        target.parent.mkdir(parents=True,exist_ok=True)
                        with NamedTemporaryFile(suffix='.jsonl',dir=target.parent,delete=False) as f:temp_output=Path(f.name)
                        stream = temp_output.open('w',encoding='utf-8')
                        for previous in records:stream.write(_json(previous)+'\n')
                        records.clear()
                    if stream is None:records.append(record)
                    else:stream.write(_json(record)+'\n')
        if fingerprints != [(p.stat().st_size,p.stat().st_mtime_ns) for p in paths]:
            raise ValueError('订单分区在对比期间发生变化')
        if stream is not None:
            stream.close(); stream=None; temp_output.replace(target)
        elif target is not None:
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_text('',encoding='utf-8')
        return dict(order_sku_differences=records,order_diff_complete=True,order_diff_count=count,
                    order_diff_jsonl=str(target) if target is not None else None,excluded_unmapped=excluded)
    finally:
        if stream is not None:stream.close()
        if temp_output is not None:temp_output.unlink(missing_ok=True)
