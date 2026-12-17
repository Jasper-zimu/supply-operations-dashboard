from datetime import date, timedelta
import json
import sqlite3

import pyarrow as pa
import pyarrow.parquet as pq

from app.storage import ResultStore
from app.refund import REFUND_ENGINE_VERSION
from app import score_facts as facts
from app.timeliness import SHIPPING_DAILY_BASIS, SHIPPING_DAILY_ENGINE_VERSION

DAY = date(2026, 11, 20)
SHIPPING = dict(timeliness_basis=SHIPPING_DAILY_BASIS, engine_version=SHIPPING_DAILY_ENGINE_VERSION,
                observation_date='2026-11-20')


def row(sku='1', no='A', **kw):
    return dict(supplier='同名商家', supplier_no=no, identity='partner', **{'牵牛花sku':sku, 'mtSku':sku}, **kw)


def save(store, tmp_path, metric, business, roles, **kw):
    paths = {}
    for role, rows in roles.items():
        path = tmp_path / (metric + role + str(len(store.list_results())) + '.parquet')
        pq.write_table(pa.Table.from_pylist(rows) if rows else pa.table({'business_date': pa.array([], type=pa.string())}), path)
        paths[role] = str(path)
    m = store.save_mapping({})
    if metric == 'refund':
        kw.setdefault('provenance', {'observation_date': (date.fromisoformat(business)+timedelta(days=30)).isoformat()})
    rule = REFUND_ENGINE_VERSION if metric=='refund' else kw.get('provenance',{}).get('engine_version','test')
    return store.save_result(metric, business, dict(business_date=business, details=paths, **kw), m, rule, {})


def store_at(tmp_path):
    return ResultStore(tmp_path / 'results.sqlite3')


def test_shortage_excludes_force_before_dedup_and_uses_zero_supply_fallback(tmp_path):
    store = store_at(tmp_path)
    source = save(store, tmp_path, 'shortage', '2026-11-19', {
        'web_supply': [],
        'web_shortage': [row('1', **{'计划状态说明':'强凑过高 库存不足'}), row('1', **{'计划状态说明':'库存不足'}), row('2', **{'计划状态说明':'其他异常'}), row('3', no='B', **{'计划状态说明':'sku信息不存在'})],
        'batch_shortage': [row('4', **{'计划状态说明':'小于最小起批量'}), row('5', **{'计划状态说明':'起批量不为1'}), row('6', **{'计划状态说明':'强凑过高 小于最小起批量'})]})
    status = facts.refresh_local_facts(store, DAY)
    batches, meta = facts.read_local_facts(tmp_path, DAY)
    assert status['status'] == 'partial'
    assert batches[0][:2] == ('shortage', DAY)
    a, b = batches[0][2]
    assert a['supplier'] == a['supplier_no'] == 'A'
    assert a['skus'] == ['1']
    assert (a['numerator'], a['denominator']) == (1, 3)
    assert a['audit']['effective_total_shortage'] == 3
    assert a['audit']['original_denominator'] == 0
    assert b['skus'] == ['3']
    assert a['source_result_id'] == source
    assert meta['sources']['shortage']['audit']['missing_supplier_no'] == 0


def test_timeliness_counts_order_rows_but_deduplicates_late_skus(tmp_path):
    store = store_at(tmp_path)
    save(store, tmp_path, 'timeliness', '2026-11-17', {'timeliness_orders':[
        row('1', **{'备注状态':'超时发货'}), row('1', **{'备注状态':'延迟未发'}), row('2', **{'备注状态':'准时发货'})]}, provenance=SHIPPING)
    facts.refresh_local_facts(store, DAY)
    batches, _ = facts.read_local_facts(tmp_path, DAY)
    assert batches[0][0] == 'late'
    assert batches[0][2][0]['skus'] == ['1']
    assert (batches[0][2][0]['numerator'], batches[0][2][0]['denominator']) == (1, 3)


def test_saved_refund_remains_viewable_without_awarding_points(tmp_path):
    store = store_at(tmp_path)
    save(store, tmp_path, 'refund', '2026-10-21', {'refund_orders':[
        row('1', selected=True, valid_denominator=True, merchant='5.50', denominator='20'),
        row('1', selected=False, valid_denominator=True, merchant='99', denominator='99'),
        row('2', selected=True, valid_denominator=False, merchant='9', denominator='9'),
        row('3', selected=True, valid_denominator=True, merchant='0', denominator='30'),
        row('1', no='B', selected=True, valid_denominator=True, merchant='2', denominator='10')]})
    facts.refresh_local_facts(store, DAY)
    batches, status = facts.read_local_facts(tmp_path, DAY)
    assert batches == []
    assert set(status['sources']) == {'shortage', 'late'}
    assert store.get_result('refund', '2026-10-21')['data']['details']['refund_orders']


def test_empty_read_does_not_create_files(tmp_path):
    before = list(tmp_path.iterdir())
    assert facts.read_local_facts(tmp_path, DAY)[0] == []
    assert facts.read_local_facts(tmp_path, DAY)[1]['status'] == 'waiting'
    assert list(tmp_path.iterdir()) == before


def test_missing_detail_and_unconfirmed_shipping_are_not_empty_batches(tmp_path):
    store = store_at(tmp_path)
    save(store, tmp_path, 'shortage', '2026-11-19', {})
    save(store, tmp_path, 'timeliness', '2026-11-17', {'timeliness_orders':[]})
    status = facts.refresh_local_facts(store, DAY)
    assert status['status'] == 'error'
    assert not facts.read_local_facts(tmp_path, DAY)[0]
    assert str(tmp_path) not in json.dumps(status)


def test_original_revision_idempotent_and_cached_without_reading_parquet_again(tmp_path):
    store = store_at(tmp_path)
    source = save(store, tmp_path, 'shortage', '2026-11-19', {'web_supply': [], 'web_shortage': [row(**{'计划状态说明':'库存不足'})], 'batch_shortage': []})
    m = store.save_mapping({})
    store.save_result('shortage', '2026-11-19', {}, m, 'test', {}, correction=True)
    facts.refresh_local_facts(store, DAY)
    original = facts.read_local_facts(tmp_path, DAY)[0]
    for path in tmp_path.glob('*.parquet'):
        path.unlink()
    facts.refresh_local_facts(store, DAY)
    assert facts.read_local_facts(tmp_path, DAY)[0] == original
    assert original[0][2][0]['source_result_id'] == source
    assert facts.read_local_facts(tmp_path, date(2026, 11, 19))[0] == []


def test_complete_empty_sources_are_current_and_future_sources_not_imported(tmp_path):
    store = store_at(tmp_path)
    save(store, tmp_path, 'shortage', '2026-11-19', {'web_shortage': [], 'batch_shortage': [], 'web_supply': []})
    save(store, tmp_path, 'timeliness', '2026-11-17', {'timeliness_orders': []}, provenance=SHIPPING)
    save(store, tmp_path, 'refund', '2026-10-21', {'refund_orders': []})
    save(store, tmp_path, 'refund', '2026-10-22', {'refund_orders': []})
    assert facts.refresh_local_facts(store, DAY)['status'] == 'current'
    batches, meta = facts.read_local_facts(tmp_path, DAY)
    assert len(batches) == 2
    assert all(b[2] == [] for b in batches)
    assert meta['sources']['late']['business_date'] == '2026-11-17'
    assert meta['batch_sources']['2026-11-20']['late'] == dict(business_date='2026-11-17', source_result_id=meta['sources']['late']['source_result_id'])


def test_read_existing_facts_does_not_write_files_and_uses_shanghai_day(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    store = store_at(tmp_path)
    save(store, tmp_path, 'shortage', '2026-11-19', {'web_supply': [], 'web_shortage': [], 'batch_shortage': []})
    facts.refresh_local_facts(store, DAY)
    monkeypatch.setattr(facts, 'shanghai_clock', lambda: datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc))
    before = {str(p.relative_to(tmp_path)): (p.stat().st_size, p.stat().st_mtime_ns) for p in (tmp_path/'supplier_score').iterdir()}
    assert facts.read_local_facts(tmp_path)[1]['source_date'] == '2026-11-20'
    after = {str(p.relative_to(tmp_path)): (p.stat().st_size, p.stat().st_mtime_ns) for p in (tmp_path/'supplier_score').iterdir()}
    assert before == after


def test_shipping_amount_audit_preserves_known_subtotal_and_unverified_full_amount(tmp_path):
    store = store_at(tmp_path)
    save(store, tmp_path, 'timeliness', '2026-11-17', {'timeliness_orders': [
        row('1', **{'备注状态': '超时发货', 'SKU净实付金额': '12.34', '金额状态': '完整'}),
        row('2', **{'备注状态': '延迟未发', 'SKU净实付金额': '', '金额状态': '待核查'}),
    ]}, provenance=SHIPPING)
    records = facts.refresh_local_facts(store, DAY)
    rows = facts.read_local_facts(tmp_path, DAY)[0][0][2]
    assert rows[0]['audit'] == dict(timeout_count=1, unshipped_count=1,
        late_net_paid=None, late_amount_status='待核查')
    assert len(records['sources']['late']['fingerprint']) == 64
    assert records['sources']['late']['detail_proofs'][0]['role'] == 'timeliness_orders'


def test_valid_partner_missing_number_or_sku_blocks_complete_batch(tmp_path):
    store = store_at(tmp_path)
    save(store, tmp_path, 'shortage', '2026-11-19', {'web_supply': [], 'batch_shortage': [], 'web_shortage': [row(no='', **{'计划状态说明':'库存不足'})]})
    save(store, tmp_path, 'timeliness', '2026-11-17', {'timeliness_orders':[row('', **{'备注状态':'超时发货'})]}, provenance=SHIPPING)
    meta = facts.refresh_local_facts(store, DAY)
    assert meta['sources']['shortage']['status'] == 'error'
    assert meta['sources']['late']['status'] == 'error'
    assert facts.read_local_facts(tmp_path, DAY)[0] == []


def test_local_batches_cannot_be_updated_or_deleted(tmp_path):
    store = store_at(tmp_path)
    save(store, tmp_path, 'shortage', '2026-11-19', {'web_supply': [], 'web_shortage': [], 'batch_shortage': []})
    facts.refresh_local_facts(store, DAY)
    import pytest
    with sqlite3.connect(tmp_path / 'supplier_score' / 'facts.sqlite3') as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('DELETE FROM batches')
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE batches SET rows_json='[]'")


def test_corrupt_read_snapshot_returns_sanitized_error(tmp_path):
    folder = tmp_path / 'supplier_score'
    folder.mkdir()
    (folder / 'facts.read.sqlite3').write_bytes(b'broken')
    batches, meta = facts.read_local_facts(tmp_path, DAY)
    assert batches == []
    assert meta['status'] == 'error'
    assert str(tmp_path) not in json.dumps(meta)


def test_invalid_shipping_amount_retries_after_source_is_fixed(tmp_path):
    store = store_at(tmp_path)
    late = row(**{'备注状态':'超时发货','SKU净实付金额':'NaN','金额状态':'完整'})
    save(store, tmp_path, 'timeliness', '2026-11-17', {'timeliness_orders':[late]}, provenance=SHIPPING)
    assert facts.refresh_local_facts(store, DAY)['status'] == 'error'
    assert facts.read_local_facts(tmp_path, DAY)[0] == []
    path = next(tmp_path.glob('*.parquet'))
    pq.write_table(pa.Table.from_pylist([dict(late, SKU净实付金额='2.50')]), path)
    assert facts.refresh_local_facts(store, DAY)['status'] == 'partial'
    assert facts.read_local_facts(tmp_path, DAY)[0][0][2][0]['audit']['late_net_paid'] == '2.50'


def test_parallel_refresh_publishes_one_batch(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store = store_at(tmp_path)
    save(store, tmp_path, 'shortage', '2026-11-19', {'web_supply': [], 'web_shortage': [row(**{'计划状态说明':'库存不足'})], 'batch_shortage': []})
    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(lambda _: facts.refresh_local_facts(store, DAY), range(4)))
    assert all(s['status'] == 'partial' for s in statuses)
    assert len(facts.read_local_facts(tmp_path, DAY)[0]) == 1
