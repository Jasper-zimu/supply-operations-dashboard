"""供应商积分纯函数；机器人与看板共用，不读取文件或修改输入。"""
from datetime import date, timedelta
from decimal import Decimal
from math import isfinite

RULE_VERSION = 'supplier-score-20261201.1'
START = date(2026, 11, 20)
UNITS = {'shortage': (.5, 15), 'late': (.2, 15)}


def week_start(day):
    return day - timedelta(days=day.weekday())


def _day(value):
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def weekly_delta(metric, rate):
    rate = Decimal(str(rate))
    if metric == 'shortage':
        return -5.0 if rate > Decimal('.05') else 2.0 if rate < Decimal('.01') else 0.0
    if metric == 'late':
        return -5.0 if rate <= Decimal('.97') else 2.0 if rate >= Decimal('.995') else 0.0
    return 0.0


def normalize_batches(batches, aliases):
    """只归一供应商标识，保留每行指标事实和原始输入。歧义别名不应进入映射。"""
    return [(m, _day(d), [dict(r, supplier=aliases.get(r.get('supplier'), r.get('supplier')))
                          for r in rows]) for m, d, rows in batches]


def combine_external(batches, external, supplier):
    """合并调用方提供的有效补充事件；同周负反馈由补充文件覆盖。"""
    aliases = external.get('supplier_aliases', {})
    supplier = aliases.get(supplier, supplier)
    result = normalize_batches(batches, aliases)
    manual = [dict(r) for r in external.get('manual', []) if r.get('supplier') == supplier]
    for item in external.get('feedback', []):
        if item.get('supplier') != supplier:
            continue
        monday = week_start(_day(item['week_start']))
        result = [(m, d, [r for r in rows if not (m == 'weekly' and d == monday and r.get('supplier') == supplier and r.get('kind') == 'feedback')]) for m, d, rows in result]
        result.append(('weekly', monday, [dict(supplier=supplier, kind='feedback', feedback_score=item.get('score', item.get('feedback_score')), details=item.get('details', []))]))
    return result, manual


def project_supplier(supplier, batches, asof, *, start=START, year=None, manual=()):
    asof, start = _day(asof), _day(start)
    target_year = year if year is not None else asof.year
    result = dict(score=None, events=[], rule_version=RULE_VERSION)
    if asof < start or target_year < start.year:
        return result
    stored = {}
    for metric, day, rows in batches:
        stored.setdefault((metric, _day(day)), []).extend(rows)
    pending = []

    def event(metric, kind, day, month, points, reason, **extra):
        pending.append(dict(source_key=f'{kind}:{supplier}:{metric}:{day}', supplier=supplier,
                            metric=metric, kind=kind, day=day.isoformat(), month=month,
                            year=int(month[:4]), points_delta=round(points, 6), reason=reason, **extra))

    used = {}
    for (metric, day), rows in sorted(stored.items(), key=lambda item: (item[0][1], item[0][0])):
        if metric not in UNITS or not start <= day <= asof or day.year != target_year:
            continue
        matches = [r for r in rows if r.get('supplier') == supplier]
        if not matches:
            continue
        unit, cap = UNITS[metric]
        count = len({str(sku) for r in matches for sku in r.get('skus', [])})
        month = day.strftime('%Y-%m'); key = (month, metric)
        amount = min(count * unit, max(0, cap - used.get(key, 0)))
        used[key] = used.get(key, 0) + amount
        event(metric, 'daily', day, month, -amount, f'异常SKU {count} 个；单价{unit}；月基础扣分封顶{cap}',
              numerator=sum(r.get('numerator', 0) for r in matches), denominator=sum(r.get('denominator', 0) for r in matches))

    weeks = sorted({week_start(d) for m, d in stored if m in UNITS or m == 'weekly'})
    feedback_used = {}
    for monday in weeks:
        end = monday + timedelta(days=6)
        if end > asof or end < start or monday.year != target_year:
            continue
        first = max(monday, start)
        days = [first + timedelta(days=i) for i in range((end-first).days+1)]
        legacy = [r for (m,d), rows in stored.items() if m == 'weekly' and d == monday for r in rows if r.get('supplier') == supplier]
        components = []
        for metric in UNITS:
            complete = all((metric, d) in stored for d in days)
            rows = [r for d in days for r in stored.get((metric,d), []) if r.get('supplier') == supplier]
            if complete:
                n = sum((Decimal(str(r.get('numerator', 0))) for r in rows), Decimal(0))
                den = sum((Decimal(str(r.get('denominator', 0))) for r in rows), Decimal(0))
                if den > 0:
                    rate = n/den
                    components.append(dict(metric=metric, points_delta=weekly_delta(metric, rate), numerator=float(n), denominator=float(den), rate=float(rate), reason='自然周加权比率'))
            elif not any((metric,d) in stored for d in days):
                # 兼容只有周入账、没有日报事实的导入台账。
                for row in legacy:
                    if row.get('kind') == metric:
                        components.append(dict(metric=metric, points_delta=-float(row.get('deduction',0)), reason='历史周入账'))
        month = monday.strftime('%Y-%m')
        feedback = next((r for r in reversed(legacy) if r.get('kind') == 'feedback'), None)
        if feedback:
            score = feedback.get('feedback_score', feedback.get('score'))
            amount = 5 if score is not None and float(score) <= 1 else 0
            amount = min(amount, max(0, 10-feedback_used.get(month,0)))
            feedback_used[month] = feedback_used.get(month,0)+amount
            components.append(dict(metric='feedback', points_delta=-float(amount), feedback_score=score, details=feedback.get('details', []), reason='负反馈≤1扣5分，月封顶10分'))
        if components:
            event('weekly', 'weekly', end, month, sum(c['points_delta'] for c in components), '周指标合并结算', components=components)

    for item in manual:
        day = _day(item['assessment_date']); delta = float(item['points_delta'])
        if start <= day <= asof and day.year == target_year and isfinite(delta):
            event('manual', 'manual', day, day.strftime('%Y-%m'), delta, item.get('reason',''), manual_id=item.get('id'))
            pending[-1]['source_key'] = f"manual:{item.get('id', day.isoformat())}"
    score = 100.0
    for row in sorted(pending, key=lambda r: (r['day'], {'daily':0,'weekly':1,'manual':2}[r['kind']], r['source_key'])):
        opening = score
        score = round(min(100.0, max(0.0, score + row['points_delta'])), 6)
        row.update(opening=opening, closing=score, applied_delta=round(score-opening,6))
        result['events'].append(row)
    result['score'] = round(score, 2)
    return result
