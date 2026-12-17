import importlib
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.storage import ResultStore


def service(tmp_path):
    module = importlib.import_module('app.periods')
    store = ResultStore(tmp_path / 'results.sqlite3')
    return store, module.PeriodSummaries(store, tmp_path / 'periods')


def save(store, metric, business, n=1, d=10, amount='10.005', correction=False, owner='原负责人', rule='rule-v1'):
    offset = {'shortage': 1, 'timeliness': 3, 'procurement': 1, 'refund': 30}[metric]
    observation = (date.fromisoformat(business) + timedelta(days=offset)).isoformat()
    row = dict(key='partner', label='集采商', unit='money' if metric == 'procurement' else 'rate', p0=False,
               numerator=n, denominator=d, rate=n / d if d else None)
    if metric == 'procurement':
        row.update(amount=amount, numerator=None, denominator=None, rate=None)
    supplier = {**row, 'identity': 'partner', 'supplier_id': '1', 'supplier_no': 'XNS-000001',
                'supplier': '测试供应商', 'owner': owner}
    body = dict(metrics=[row], supplier_rows=[supplier], owner_rows=[{**row, 'identity': 'partner', 'owner': owner}],
                provenance={'observation_date': observation, 'result_kind': '隔离核验', 'mapping_notice': '原日归属'})
    return store.save_result(metric, business, body, store.save_mapping({'owner': owner}), rule, {}, correction=correction)


def week(store, metric, start, **kwargs):
    return [save(store, metric, (date.fromisoformat(start) + timedelta(days=i)).isoformat(), **kwargs) for i in range(7)]


def test_weighted_week_is_not_average_of_daily_rates(tmp_path):
    s, p = service(tmp_path)
    week(s, 'shortage', '2026-10-05')
    save(s, 'shortage', '2026-10-11', n=9, d=100, correction=True)
    p.refresh(today='2026-11-15')
    report = p.summary('week', start='2026-10-05', as_of='2026-11-15')
    metric = report['metrics']['shortage']
    assert metric['complete'] and metric['status'] == '已齐备'
    row = metric['rows'][0]
    assert Decimal(row['numerator']) == 15 and Decimal(row['denominator']) == 160
    assert row['rate'] == pytest.approx(15 / 160)
    assert not report['assessment_eligible']


def test_daily_contributions_freeze_latest_initial_revision_and_keep_owner(tmp_path):
    s, p = service(tmp_path)
    save(s, 'shortage', '2026-10-05')
    chosen = save(s, 'shortage', '2026-10-05', n=2, correction=True)
    assert p.refresh(today='2026-10-20')['added'] == 1
    save(s, 'shortage', '2026-10-05', n=9, correction=True, owner='今日负责人')
    assert p.refresh(today='2026-10-20')['added'] == 0
    for day in range(6, 12):
        save(s, 'shortage', f'2026-10-{day:02d}')
    assert p.refresh(today='2026-10-20')['added'] == 6
    metric = p.summary('week', start='2026-10-05', as_of='2026-10-20')['metrics']['shortage']
    assert metric['contributions'][0]['result_id'] == chosen
    assert metric['rows'][0]['numerator'] == '8'
    assert metric['supplier_rows'][0]['owners'] == ['原负责人']
    assert metric['owner_rows'][0]['owner'] == '原负责人'
    with s.connect() as c:
        with pytest.raises(Exception, match='不可修改'):
            c.execute('DELETE FROM period_daily_contributions')


def test_missing_days_do_not_become_zero_or_formal_week_values(tmp_path):
    s, p = service(tmp_path)
    save(s, 'shortage', '2026-10-05')
    p.refresh(today='2026-10-20')
    m = p.summary('week', start='2026-10-05', as_of='2026-10-20')['metrics']['shortage']
    assert m['status'] == '待日数据' and not m['complete'] and m['rows'] == []
    assert len(m['missing_days']) == 6 and m['available_days'] == 1


def test_unfinished_week_is_not_displayed(tmp_path):
    s, p = service(tmp_path)
    save(s, 'shortage', '2026-10-05')
    p.refresh(today='2026-10-08')
    r = p.summary('week', start='2026-10-05', as_of='2026-10-08')
    assert all(m['status'] == '周未结束' and not m['rows'] for m in r['metrics'].values())


def test_refund_week_waits_for_each_payment_day_t_plus_30(tmp_path):
    s, p = service(tmp_path)
    week(s, 'refund', '2026-10-05')
    assert p.refresh(today='2026-11-09')['added'] == 6
    before = p.summary('week', start='2026-10-05', as_of='2026-11-09')['metrics']['refund']
    assert before['status'] == '待成熟' and not before['rows']
    assert before['maturity_date'] == '2026-11-10'
    p.refresh(today='2026-11-10')
    assert p.summary('week', start='2026-10-05', as_of='2026-11-10')['metrics']['refund']['complete']


def test_mtd_uses_each_metrics_mature_business_cutoff_and_keeps_refund_baseline(tmp_path):
    s, p = service(tmp_path)
    for day in range(1, 5):
        for metric in ('shortage', 'timeliness', 'procurement'):
            save(s, metric, f'2026-10-{day:02d}')
    p.refresh(today='2026-10-04')
    r = p.summary('mtd', month='2026-10', as_of='2026-10-04')
    assert r['metrics']['shortage']['business_end'] == '2026-10-03'
    assert r['metrics']['timeliness']['business_end'] == '2026-10-01'
    assert r['metrics']['procurement']['rows'][0]['amount'] == '30.015'
    assert r['metrics']['refund']['status'] == '原MTD基线待接入'
    assert r['metrics']['refund']['rows'] == []


def test_complete_zero_denominator_stays_none(tmp_path):
    s, p = service(tmp_path)
    week(s, 'shortage', '2026-10-05', n=0, d=0)
    p.refresh(today='2026-10-20')
    row = p.summary('week', start='2026-10-05', as_of='2026-10-20')['metrics']['shortage']['rows'][0]
    assert row['numerator'] == '0' and row['denominator'] == '0' and row['rate'] is None


def test_adjacent_week_comparison_uses_percentage_points(tmp_path):
    s, p = service(tmp_path)
    week(s, 'shortage', '2026-10-05', n=1, d=10)
    week(s, 'shortage', '2026-10-12', n=2, d=10)
    p.refresh(today='2026-10-30')
    r = p.summary('week', start='2026-10-12', as_of='2026-10-30')
    assert r['comparison_start'] == '2026-10-05'
    change = r['metrics']['shortage']['rows'][0]['comparison']
    assert change['unit'] == '百分点' and Decimal(change['value']) == Decimal(10)


def test_amount_change_zero_baseline_is_undefined_and_negative_net_is_kept(tmp_path):
    s, p = service(tmp_path)
    week(s, 'procurement', '2026-10-05', amount='0')
    week(s, 'procurement', '2026-10-12', amount='-1.001')
    p.refresh(today='2026-10-30')
    row = p.summary('week', start='2026-10-12', as_of='2026-10-30')['metrics']['procurement']['rows'][0]
    assert row['amount'] == '-7.007'
    assert row['comparison']['value'] is None and row['comparison']['status'] == '比较基数为0'


def test_week_label_belongs_to_monday_month_and_rejects_non_monday(tmp_path):
    _, p = service(tmp_path)
    r = p.summary('week', start='2026-09-28', as_of='2026-10-30')
    assert r['label'] == '9月W4' and r['end'] == '2026-10-04'
    with pytest.raises(ValueError, match='周一'):
        p.summary('week', start='2026-10-01', as_of='2026-10-30')


def test_invalid_observation_does_not_pin_or_accept_an_immature_result(tmp_path):
    s, p = service(tmp_path)
    identity = save(s, 'shortage', '2026-10-05')
    # 另建更正版本，明确不匹配的观察日不能静默借用其他批次。
    r = s.get_result('shortage', '2026-10-05', identity)
    r['data']['provenance']['observation_date'] = '2026-10-08'
    s.save_result('shortage', '2026-10-05', r['data'], r['mapping_version'], 'v2', {}, correction=True)
    p.refresh(today='2026-10-20')
    chosen = p.summary('week', start='2026-10-05', as_of='2026-10-20')['metrics']['shortage']['contributions'][0]
    assert chosen['result_id'] == identity


def test_export_contains_status_sources_and_safe_text(tmp_path):
    from openpyxl import load_workbook
    s, p = service(tmp_path)
    week(s, 'shortage', '2026-10-05', owner='=危险公式')
    p.refresh(today='2026-10-30')
    path = p.export('week', start='2026-10-05', as_of='2026-10-30')
    w = load_workbook(path, read_only=True, data_only=False)
    assert {'周期汇总', '供应商原日归属累计', '负责人原日归属累计', '每日贡献与版本', '核查说明'} <= set(w.sheetnames)
    assert any('待日数据' in str(v) for row in w['周期汇总'].iter_rows(values_only=True) for v in row)
    assert any(c.value == '=危险公式' and c.data_type == 's' for row in w['负责人原日归属累计'] for c in row)
    w.close()


def test_supplier_and_owner_period_rows_keep_only_original_partner_membership(tmp_path):
    s, p = service(tmp_path)
    identities = week(s, 'shortage', '2026-10-05')
    for identity in identities:
        with s.connect() as c:
            saved = dict(c.execute('SELECT * FROM results WHERE id=?', (identity,)).fetchone())
        import json
        body = json.loads(saved['data'])
        for role in ('supplier_rows', 'owner_rows'):
            body[role].append({**body[role][0], 'identity': 'pending', 'numerator': 9, 'owner': '范围外负责人'})
        s.save_result('shortage', saved['business_date'], body, saved['mapping_version'], 'v2', {}, correction=True)
    p.refresh(today='2026-10-30')
    body = p.summary('week', start='2026-10-05', as_of='2026-10-30')['metrics']['shortage']
    assert len(body['supplier_rows']) == len(body['owner_rows']) == 1
    assert body['supplier_rows'][0]['numerator'] == '7'


def test_unmergeable_core_row_is_not_frozen_as_a_valid_daily_contribution(tmp_path, monkeypatch):
    s, p = service(tmp_path)
    save(s, 'shortage', '2026-10-05')
    module = importlib.import_module('app.periods')
    monkeypatch.setattr(module, 'normalized_metrics', lambda r: [dict(key='link', numerator=None, denominator=None, presentation_status='保存明细缺失')])
    report = p.refresh(today='2026-10-30')
    assert report['added'] == 0 and len(report['errors']) == 1


def test_procurement_structure_shares_recomputed_from_total_net_amounts(tmp_path):
    s, p = service(tmp_path)
    for identity in week(s, 'procurement', '2026-10-05', amount='3.005'):
        r = next(x for x in s.list_results() if x['id'] == identity)
        result = s.get_result('procurement', r['business_date'], identity)
        result['data']['metrics'].append({**result['data']['metrics'][0], 'key': 'procurement', 'amount': '10'})
        s.save_result('procurement', r['business_date'], result['data'], r['mapping_version'], 'v2', {}, correction=True)
    p.refresh(today='2026-10-30')
    row = p.summary('week', start='2026-10-05', as_of='2026-10-30')['metrics']['procurement']['rows'][0]
    assert row['amount'] == '21.035' and Decimal(row['share']) == Decimal('0.3005')


def test_concurrent_correction_is_not_locked_as_stale_initial_revision(tmp_path, monkeypatch):
    s, p = service(tmp_path)
    save(s, 'shortage', '2026-10-05')
    module = importlib.import_module('app.periods')
    original = module.normalized_metrics
    def changed(result):
        save(s, 'shortage', '2026-10-05', n=9, correction=True)
        return original(result)
    monkeypatch.setattr(module, 'normalized_metrics', changed)
    assert p.refresh(today='2026-10-30')['added'] == 0
    monkeypatch.setattr(module, 'normalized_metrics', original)
    assert p.refresh(today='2026-10-30')['added'] == 1


def test_partial_p0_entity_rows_are_not_reported_as_complete(tmp_path):
    s, p = service(tmp_path)
    for i, identity in enumerate(week(s, 'shortage', '2026-10-05')):
        r = s.get_result('shortage', f'2026-10-{5+i:02d}', identity)
        body = r['data']; body['metrics'].append({**body['metrics'][0], 'key': 'partner_p0', 'p0': True, 'numerator': None if i==6 else 1, 'denominator': None if i==6 else 10})
        if i<6:
            for role in ('supplier_rows','owner_rows'):
                body[role].append({**body[role][0], 'p0': True})
        s.save_result('shortage', r['business_date'], body, r['mapping_version'], 'v2', {}, correction=True)
    p.refresh(today='2026-10-30')
    body=p.summary('week',start='2026-10-05',as_of='2026-10-30')['metrics']['shortage']
    for role in ('supplier_rows','owner_rows'):
        row=next(r for r in body[role] if r['p0'])
        assert not row['complete'] and row['numerator'] is None


def test_refund_cutover_projects_corrections_without_adding_mixed_scope_week(tmp_path):
    from app.dashboard_days import dashboard_days
    from app.refund import REFUND_ENGINE_VERSION

    store, periods = service(tmp_path)
    originals = week(store, 'refund', '2026-10-19')
    periods.refresh(today='2026-11-25')
    corrected = save(store, 'refund', '2026-10-21', d=5, correction=True, rule=REFUND_ENGINE_VERSION)
    save(store, 'refund', '2026-10-21', d=99, correction=True)
    body = periods.summary('week', start='2026-10-19', as_of='2026-11-25')['metrics']['refund']
    assert body['status'] == '跨新旧商责退款口径' and not body['rows']
    assert body['contributions'][2]['result_id'] == corrected
    assert dashboard_days(store, '2026-11-20', 1)[0]['results']['refund']['id'] == corrected
    with store.connect() as c:
        assert c.execute("SELECT result_id FROM period_daily_contributions WHERE metric='refund' AND business_date='2026-10-21'").fetchone()[0] == originals[2]

    week(store, 'refund', '2026-10-26', n=2, d=20, rule=REFUND_ENGINE_VERSION)
    body = periods.summary('week', start='2026-10-26', as_of='2026-12-01')['metrics']['refund']
    assert body['complete'] and body['rows'][0]['denominator'] == '140'
