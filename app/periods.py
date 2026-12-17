"""累计原日贡献的业务自然周与MTD；不读取原始订单、不生成独立月考核。"""
import calendar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
import threading

import xlsxwriter

from .dashboard_days import OFFSETS
from .presentation import NAMES, normalized_metrics
from .storage import encode, now
from .refund import REFUND_CUTOVER_PAYMENT, REFUND_ENGINE_VERSION

VERSION = 'periods-20261030.1'
METRICS = tuple(OFFSETS)
NOTICE = ('按业务日期累计已锁定的原日分子分母和净金额，不平均日率；新增日贡献正常纳入，'
          '已有日贡献不随更正或月报回刷。身份及负责人沿用原日保存归属；'
          '48H有效揽收按已验证的独立补算只读投影，缺少新结果按缺日处理，不改写旧发货贡献；'
          '商责退款采用已重算的1688日贡献，跨新旧口径的周不展示合并比率。'
          '本结果不是独立月报，也不用于直接核定罚款或积分。')


def pickup_contribution(result):
    """只读使用已确认揽收补算，保留原结果编号及独立补算版本。"""
    from .pickup_history import confirmed_pickup
    data=result['data'];pro=data.get('provenance',{})
    if not confirmed_pickup(data):return None
    rows=normalized_metrics(result)
    if not rows:return None
    return dict(result_id=result['id'],metric='timeliness',business_date=result['business_date'],
        observation_date=pro.get('observation_date'),revision=result['revision'],
        mapping_version=result['mapping_version'],rule_version=pro['pickup_rule_version'],
        p0_version=pro.get('p0_version'),result_kind=pro.get('result_kind'),
        mapping_notice=pro.get('mapping_notice'),engine_version=VERSION,
        metrics=[r for r in rows if not r['key'].startswith('category:')],
        supplier_rows=data.get('supplier_rows',[]),owner_rows=data.get('owner_rows',[]),
        timeliness_basis='pickup48h',pickup_candidate_id=pro.get('pickup_candidate_id'),
        projection_notice='独立48H有效揽收只读投影；旧发货日贡献未改写')


def shanghai_today():
    return datetime.now(timezone(timedelta(hours=8))).date()


def day(value):
    try:
        parsed = date.fromisoformat(value)
    except (ValueError, TypeError):
        raise ValueError('日期须为YYYY-MM-DD') from None
    if parsed.isoformat() != value:
        raise ValueError('日期须为YYYY-MM-DD')
    return parsed


def dates(start, end):
    return [(start + timedelta(days=i)).isoformat() for i in range(max(0, (end - start).days + 1))]


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError('保存的累计数值无效') from None
    if not result.is_finite():
        raise ValueError('保存的累计数值无效')
    return result


def text(value):
    return format(value, 'f') if value is not None else None


def total(rows, money=False):
    fields = ('amount',) if money else ('numerator', 'denominator')
    result = {}
    for field in fields:
        values = [number(r.get(field)) for r in rows]
        result[field] = sum(values, Decimal(0)) if all(v is not None for v in values) else None
    valid = all(v is not None for v in result.values())
    ratio = None if money or not valid or not result['denominator'] else result['numerator'] / result['denominator']
    return {**{k: text(v) for k, v in result.items()}, 'rate': float(ratio) if ratio is not None else None,
            'status': '已齐备' if valid else '待原日字段', 'complete': valid}


def comparison(current, previous, metric):
    unit = '相对百分比' if metric == 'procurement' else '百分点'
    result = {'unit': unit, 'value': None, 'status': '比较期不完整'}
    if not previous or not current['complete'] or not previous['complete']:
        return result
    if metric == 'procurement':
        a, b = number(current['amount']), number(previous['amount'])
        if b == 0:
            return {**result, 'status': '比较基数为0'}
        change = (a - b) / b * 100
    else:
        a, b = number(current['denominator']), number(previous['denominator'])
        if not a or not b:
            return {**result, 'status': '分母为0'}
        change = (number(current['numerator']) / a - number(previous['numerator']) / b) * 100
    return {**result, 'value': text(change), 'status': '可比较'}


class PeriodSummaries:
    def __init__(self, store, folder):
        self.store = store
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.stop_event = threading.Event()
        self.thread = None
        with store.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS period_daily_contributions (
                metric TEXT NOT NULL, business_date TEXT NOT NULL,
                result_id TEXT NOT NULL REFERENCES results(id), payload TEXT NOT NULL,
                created_at TEXT NOT NULL, PRIMARY KEY(metric,business_date));''')
            for operation in ('UPDATE', 'DELETE'):
                c.execute(f'''CREATE TRIGGER IF NOT EXISTS immutable_period_daily_{operation}
                    BEFORE {operation} ON period_daily_contributions
                    BEGIN SELECT RAISE(ABORT, '周期原日贡献不可修改，请另走更正流程'); END''')

    def refresh(self, today=None):
        current = day(today) if today else shanghai_today()
        with self.store.connect() as c:
            existing = {(r['metric'], r['business_date']) for r in c.execute('SELECT metric,business_date FROM period_daily_contributions')}
        groups = {}
        for result in self.store.list_results():
            key = result['metric'], result['business_date']
            if result['metric'] in METRICS and key not in existing:
                groups.setdefault(key, []).append(result)
        pending, errors = [], []
        for (metric, business), candidates in groups.items():
            observation = day(business) + timedelta(days=OFFSETS[metric])
            if observation > current:
                continue
            for candidate in sorted(candidates, key=lambda r: r['revision'], reverse=True):
                result = self.store.get_result(metric, business) if metric=='timeliness' else self.store.get_result(metric, business, candidate['id'])
                data = result['data']
                provenance = data.get('provenance', {})
                if metric=='timeliness':
                    from .pickup_history import confirmed_pickup
                    if not confirmed_pickup(data):break
                actual = provenance.get('observation_date') or data.get('observation_date') or provenance.get('snapshot_date')
                if actual != observation.isoformat():
                    continue
                try:
                    rows = normalized_metrics(result)
                    if not rows or any(r.get('presentation_status') for r in rows if not r['key'].startswith('category:')):
                        raise ValueError('核心指标无法可靠规范化，补齐保存明细后再登记')
                    body = dict(result_id=result['id'], metric=metric, business_date=business,
                                observation_date=actual, revision=result['revision'],
                                mapping_version=result['mapping_version'], rule_version=result['rule_version'],
                                p0_version=result['p0_version'], result_kind=provenance.get('result_kind'),
                                mapping_notice=provenance.get('mapping_notice'), engine_version=VERSION,
                                metrics=[r for r in rows if not r['key'].startswith('category:') and r.get('unit', 'rate') in ('rate', 'money')],
                                supplier_rows=data.get('supplier_rows', []), owner_rows=data.get('owner_rows', []))
                    if metric=='timeliness':body=pickup_contribution(result)
                    for r in body['metrics'] + body['supplier_rows'] + body['owner_rows']:
                        for field in ('numerator', 'denominator', 'amount'):
                            number(r.get(field))
                    pending.append((metric, business, result['id'], encode(body), now()))
                except (ValueError, OSError) as exc:
                    errors.append({'metric': metric, 'business_date': business, 'result_id': result['id'], 'error': str(exc)})
                # 最新匹配观察日的版本无法汇总时，保留错误，不退回另一套数值。
                break
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            count = c.total_changes
            for candidate in pending:
                metric, business, result_id, payload, created = candidate
                expected = (day(business) + timedelta(days=OFFSETS[metric])).isoformat()
                latest = None
                order='ASC' if metric=='timeliness' else 'DESC'
                for row in c.execute('SELECT id,data FROM results WHERE metric=? AND business_date=? ORDER BY revision '+order, (metric, business)):
                    data = json.loads(row['data']); pro = data.get('provenance', {})
                    actual = pro.get('observation_date') or data.get('observation_date') or pro.get('snapshot_date')
                    if actual == expected:
                        latest = row['id']; break
                if latest != result_id:
                    errors.append(dict(metric=metric,business_date=business,result_id=result_id,error='日版本在登记期间更新，下轮重新读取'))
                    continue
                c.execute('INSERT OR IGNORE INTO period_daily_contributions VALUES (?,?,?,?,?)', candidate)
            added = c.total_changes - count
            registered = c.execute('SELECT COUNT(*) FROM period_daily_contributions').fetchone()[0]
        return dict(added=added, registered=registered, errors=errors, version=VERSION, reran_daily=False)

    def _read(self, start, end, as_of):
        if start > end:
            return []
        with self.store.connect() as c:
            values = [json.loads(r['payload']) for r in c.execute(
                'SELECT payload FROM period_daily_contributions WHERE business_date>=? AND business_date<=? ORDER BY business_date,metric',
                (start.isoformat(), end.isoformat()))]
        # 旧发货贡献保持不可变；揽收改从已验证的当前补算读取，绝不重标旧率。
        output=[r for r in values if r['metric']!='timeliness' and r['observation_date']<=as_of.isoformat()]
        business_days={r['business_date'] for r in self.store.list_results() if r['metric']=='timeliness'
                       and start.isoformat()<=r['business_date']<=end.isoformat()}
        for business in sorted(business_days):
            result=self.store.get_result('timeliness',business)
            contribution=pickup_contribution(result) if result else None
            if contribution and contribution['observation_date'] and contribution['observation_date']<=as_of.isoformat():
                output.append(contribution)
        refund_days = {r['business_date'] for r in self.store.list_results()
                       if r['metric']=='refund' and r['rule_version']==REFUND_ENGINE_VERSION
                       and max(start.isoformat(),REFUND_CUTOVER_PAYMENT)<=r['business_date']<=end.isoformat()}
        for business in sorted(refund_days):
            result = self.store.get_result('refund',business)
            data = result['data']
            observation = data.get('provenance',{}).get('observation_date')
            expected = (day(business)+timedelta(days=OFFSETS['refund'])).isoformat()
            if observation!=expected or observation>as_of.isoformat():
                continue
            rows = normalized_metrics(result)
            if not rows or any(r.get('presentation_status') for r in rows if not r['key'].startswith('category:')):
                continue
            output = [r for r in output if (r['metric'],r['business_date'])!=('refund',business)]
            output.append(dict(result_id=result['id'],metric='refund',business_date=business,
                               observation_date=observation,revision=result['revision'],
                               mapping_version=result['mapping_version'],rule_version=result['rule_version'],
                               p0_version=result['p0_version'],metrics=[r for r in rows if not r['key'].startswith('category:')],
                               supplier_rows=data.get('supplier_rows',[]),owner_rows=data.get('owner_rows',[])))
        return sorted(output,key=lambda r:(r['business_date'],r['metric']))

    def _aggregate(self, metric, contributions):
        indexed = [{r['key']: r for r in c['metrics']} for c in contributions]
        keys = dict.fromkeys(r['key'] for c in contributions for r in c['metrics'])
        rows = []
        for key in keys:
            present = [m[key] for m in indexed if key in m]
            first = present[0]
            r = {k: first.get(k) for k in ('key', 'label', 'p0', 'unit')}
            r.update(total(present, metric == 'procurement'))
            if len(present) != len(contributions):
                r.update(complete=False, status='原日指标字段不齐备', rate=None)
                for f in ('amount',) if metric == 'procurement' else ('numerator', 'denominator'):
                    r[f] = None
            rows.append(r)
        if metric == 'procurement':
            by_key = {r['key']: r for r in rows}
            for r in rows:
                root = by_key.get('procurement_p0' if r.get('p0') else 'procurement', {})
                denominator = number(root.get('amount'))
                amount = number(r.get('amount'))
                r['share'] = text(amount / denominator) if denominator and amount is not None else None
        dimensions = {}
        for role in ('supplier_rows', 'owner_rows'):
            grouped = {}
            for c in contributions:
                for r in c[role]:
                    identity, flag, owner = r.get('identity'), bool(r.get('p0')), r.get('owner')
                    if identity != 'partner':
                        continue
                    if role == 'supplier_rows':
                        stable = ('id', str(r['supplier_id'])) if r.get('supplier_id') else ('no', r['supplier_no']) if r.get('supplier_no') else ('raw', r.get('supplier'))
                        key = (identity, flag, stable)
                    else:
                        key = (identity, flag, owner)
                    target = grouped.setdefault(key, {'rows': [], 'owners': set()})
                    target['rows'].append(r)
                    target['owners'].add(owner or '未匹配')
            dimensions[role] = []
            for target in grouped.values():
                first = target['rows'][-1]
                item = {k: first.get(k) for k in ('identity', 'p0', 'supplier_id', 'supplier_no', 'supplier', 'owner')}
                item.update(total(target['rows'], metric == 'procurement'))
                base_key = 'partner_p0' if item.get('p0') else 'partner'
                base = next((r for r in rows if r['key'] == base_key), None)
                if not base or not base['complete']:
                    item.update(complete=False,status='原日范围字段不齐备',rate=None)
                    for field in ('amount',) if metric == 'procurement' else ('numerator','denominator'):
                        item[field] = None
                if role == 'supplier_rows':
                    item.pop('owner', None)
                    item['owners'] = sorted(target['owners'])
                dimensions[role].append(item)
        return rows, dimensions

    def _metric(self, kind, metric, start, end, as_of, saved):
        business_end = min(end, as_of - timedelta(days=OFFSETS[metric])) if kind == 'mtd' else end
        expected = dates(start, business_end)
        maturity = end + timedelta(days=OFFSETS[metric])
        contributions = [r for r in saved if r['metric'] == metric and start.isoformat() <= r['business_date'] <= business_end.isoformat()]
        available = {r['business_date'] for r in contributions}
        missing = [d for d in expected if d not in available]
        status = '已齐备'
        if kind == 'mtd' and metric == 'refund':
            status = '原MTD基线待接入'
        elif kind == 'week' and end >= as_of:
            status = '周未结束'
        elif kind == 'week' and maturity > as_of:
            status = '待成熟'
        elif not expected:
            status = '尚无成熟业务日'
        elif missing:
            status = '待日数据'
        elif metric=='refund' and len({r.get('rule_version')==REFUND_ENGINE_VERSION for r in contributions})>1:
            status = '跨新旧商责退款口径'
        complete = status == '已齐备'
        rows, dimensions = self._aggregate(metric, contributions) if complete else ([], {'supplier_rows': [], 'owner_rows': []})
        public = [{k: r.get(k) for k in ('result_id', 'metric', 'business_date', 'observation_date', 'revision',
                                         'mapping_version', 'rule_version', 'p0_version', 'result_kind', 'mapping_notice',
                                         'timeliness_basis','pickup_candidate_id','projection_notice')}
                  for r in contributions]
        return dict(status=status, complete=complete, business_start=start.isoformat(),
                    business_end=business_end.isoformat() if expected else None, maturity_date=maturity.isoformat(),
                    expected_days=len(expected), available_days=len(available), missing_days=missing,
                    rows=rows, contributions=public, **dimensions)

    def summary(self, kind, *, start=None, month=None, as_of=None):
        current = day(as_of) if as_of else shanghai_today()
        if kind == 'week':
            a = day(start)
            if a.weekday() != 0:
                raise ValueError('自然周起始日必须为周一')
            b = a + timedelta(days=6)
            label = f'{a.month}月W{(a.day - 1) // 7 + 1}'
        elif kind == 'mtd':
            if not isinstance(month, str) or len(month) != 7:
                raise ValueError('月份须为YYYY-MM')
            a = day(month + '-01')
            b = a.replace(day=calendar.monthrange(a.year, a.month)[1])
            label = month + '月内累计'
        else:
            raise ValueError('周期须为week或mtd')
        saved = self._read(a - timedelta(days=7) if kind == 'week' else a, b, current)
        result = dict(kind=kind, label=label, start=a.isoformat(), end=b.isoformat(), as_of=current.isoformat(),
                      version=VERSION, notice=NOTICE, assessment_eligible=False, comparison_start=None,
                      metrics={m: self._metric(kind, m, a, b, current, saved) for m in METRICS})
        if kind == 'week':
            previous_start, previous_end = a - timedelta(days=7), a - timedelta(days=1)
            result['comparison_start'] = previous_start.isoformat()
            for metric, body in result['metrics'].items():
                previous = self._metric(kind, metric, previous_start, previous_end, current, saved)
                index = {r['key']: r for r in previous['rows']}
                for row in body['rows']:
                    row['comparison'] = comparison(row, index.get(row['key']), metric)
        return result

    def export(self, kind, **kwargs):
        result = self.summary(kind, **kwargs)
        folder = self.folder / 'exports'
        folder.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(suffix='.xlsx', dir=folder, delete=False) as f:
            path = Path(f.name)
        try:
            with xlsxwriter.Workbook(path, {'strings_to_formulas': False, 'strings_to_urls': False}) as wb:
                main = wb.add_worksheet('周期汇总')
                suppliers = wb.add_worksheet('供应商原日归属累计')
                owners = wb.add_worksheet('负责人原日归属累计')
                source = wb.add_worksheet('每日贡献与版本')
                notes = wb.add_worksheet('核查说明')
                main.write_row(0, 0, ['指标', '范围', 'P0', '状态', '业务日起', '业务日止', '已保存天数', '应有天数', '缺失日期', '分子', '分母', '率', '净金额', '占比', '相邻周变化', '变化单位'])
                entity_headers = ['指标', '身份', 'P0', '供应商编号', '供应商名称', '原日负责人', '分子', '分母', '率', '净金额']
                suppliers.write_row(0, 0, entity_headers)
                owners.write_row(0, 0, entity_headers)
                source_headers = ['指标', '业务日期', '观察日期', '结果编号', '修订', '规则版本', '映射版本', 'P0版本', '来源性质', '归属说明','揽收补算版本','投影说明']
                source.write_row(0, 0, source_headers)
                line, supplier_line, owner_line, source_line = 1, 1, 1, 1
                for metric, body in result['metrics'].items():
                    for r in body['rows'] or [{}]:
                        change = r.get('comparison', {})
                        main.write_row(line, 0, [NAMES[metric], r.get('label'), r.get('p0'), r.get('status') if body['complete'] else body['status'], body['business_start'], body['business_end'], body['available_days'], body['expected_days'], '、'.join(body['missing_days']), r.get('numerator'), r.get('denominator'), r.get('rate'), r.get('amount'), r.get('share'), change.get('value'), change.get('unit')])
                        line += 1
                    for role, sheet in (('supplier_rows', suppliers), ('owner_rows', owners)):
                        for r in body[role]:
                            row_index = supplier_line if role == 'supplier_rows' else owner_line
                            sheet.write_row(row_index, 0, [NAMES[metric], r.get('identity'), r.get('p0'), r.get('supplier_no'), r.get('supplier'), ' / '.join(r['owners']) if role == 'supplier_rows' else r.get('owner'), r.get('numerator'), r.get('denominator'), r.get('rate'), r.get('amount')])
                            if role == 'supplier_rows':
                                supplier_line += 1
                            else:
                                owner_line += 1
                    for r in body['contributions']:
                        source.write_row(source_line, 0, [NAMES[metric], r['business_date'], r['observation_date'], r['result_id'], r['revision'], r['rule_version'], r['mapping_version'], r['p0_version'], r['result_kind'], r['mapping_notice'],r.get('pickup_candidate_id'),r.get('projection_notice')])
                        source_line += 1
                for i, item in enumerate([['周期', result['label']], ['业务日起止', result['start'], result['end']], ['观察日期', result['as_of']], ['版本', VERSION], ['说明', NOTICE], ['商责MTD', '原独立基线待接入，不借用支付月累计'], ['外部评分', '不平均周分或周期分，不虚构每日分'], ['缺失数据', '不完整周期不展示完整数值，缺日不补0']]):
                    notes.write_row(i, 0, item)
                for sheet in (main, suppliers, owners, source):
                    sheet.freeze_panes(1, 2)
                    sheet.set_column(0, 15, 22)
                notes.set_column(0, 0, 20)
                notes.set_column(1, 2, 90)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return path

    def start(self):
        self.thread = threading.Thread(target=self._loop, name='周期原日贡献登记', daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.refresh()
            except Exception:
                logging.exception('周期贡献登记失败，原日结果保持不变，下轮重试')
            self.stop_event.wait(60)

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=10)
