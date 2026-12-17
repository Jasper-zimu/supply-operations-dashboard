"""特殊变动使用隔离台账，验证追加历史与严格的服务边界。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import sqlite3

import pytest

from app.score_adjustments import ScoreAdjustments
from app.storage import ResultStore


SUPPLIER = {'supplier_no': 'SUP-001', 'supplier_name': '甲供应商', 'owner': '张三'}


def body(**changes):
    return dict(supplier_no='SUP-001', kind='points', sign='+', amount='1.25',
                reason='核定履约奖励', request_id='request-00000001') | changes


@pytest.fixture
def ledger(tmp_path):
    return ScoreAdjustments(ResultStore(tmp_path / 'results.sqlite3'), today='2026-11-19')


@pytest.mark.parametrize('kind,sign,points,fine', [
    ('points', '+', '1.25', '0.00'), ('points', '-', '-1.25', '0.00'),
    ('fine', '+', '0.00', '1.25'),
])
def test_record_uses_verified_supplier_and_server_day(ledger, kind, sign, points, fine):
    event = ledger.record(body(kind=kind, sign=sign), SUPPLIER)
    assert event['supplier_no'] == 'SUP-001'
    assert event['supplier_name'] == '甲供应商'
    assert event['owner'] == '张三'
    assert event['assessment_date'] == '2026-11-19'
    assert event['points_delta'] == points and event['fine_amount'] == fine
    assert event['amount'] == '1.25'
    assert event['action'] == 'record' and event['target_id'] is None
    assert ledger.events() == [event]
    changed_supplier = dict(SUPPLIER, supplier_name='新名称', owner='李四')
    assert ledger.record(body(kind=kind, sign=sign), changed_supplier) == event
    assert ledger.events()[0]['owner'] == '张三'


def test_start_day_and_default_shanghai_clock(tmp_path, monkeypatch):
    import app.score_adjustments as module
    store = ResultStore(tmp_path / 'isolated.sqlite3')
    early = ScoreAdjustments(store, today='2026-11-18')
    with pytest.raises(ValueError, match='2026-11-19'):
        early.record(body(), SUPPLIER)
    assert early.events() == []
    monkeypatch.setattr(module, 'shanghai_clock', lambda: datetime(2026, 11, 19, 0, 0, tzinfo=timezone.utc))
    assert ScoreAdjustments(store).record(body(), SUPPLIER)['assessment_date'] == '2026-11-19'
    assert ScoreAdjustments(store, today=date(2026, 11, 20)).record(body(request_id='request-00000002'), SUPPLIER)['assessment_date'] == '2026-11-20'


@pytest.mark.parametrize('amount', [None, 1, 1.25, True, '', '0', '0.00', '-1', '+1',
    '1.001', '1e3', 'NaN', 'Infinity', '=1+1', '@SUM(A1)', ' 1', '１', '9' * 129])
def test_invalid_amounts_never_write(ledger, amount):
    with pytest.raises(ValueError):
        ledger.record(body(amount=amount), SUPPLIER)
    assert ledger.events() == []


@pytest.mark.parametrize('changes', [
    {'kind': 'other'}, {'sign': '−'}, {'kind': 'fine', 'sign': '-'},
    {'reason': ''}, {'reason': '   '}, {'reason': '字' * 501},
    {'request_id': 'short'}, {'request_id': 'r' * 65}, {'request_id': '中文' * 10},
    {'request_id': 'request-000000_1'}, {'supplier_no': 'SUP-002'},
    {'assessment_date': '2028-01-01'}, {'supplier_name': '伪造名称'}, {'owner': '伪造负责人'},
])
def test_invalid_parameters_and_client_metadata_never_write(ledger, changes):
    with pytest.raises(ValueError):
        ledger.record(body(**changes), SUPPLIER)
    assert ledger.events() == []


@pytest.mark.parametrize('supplier', [None, {}, {'supplier_no': 'SUP-001'},
    {'supplier_no': 'SUP-002', 'supplier_name': '乙'},
    {'supplier_no': 'SUP-001', 'supplier_name': ''}])
def test_requires_matching_verified_supplier(ledger, supplier):
    with pytest.raises(ValueError):
        ledger.record(body(), supplier)


def test_missing_fields_and_non_mapping_body_rejected(ledger):
    for value in [None, [], {k: v for k, v in body().items() if k != 'reason'}]:
        with pytest.raises(ValueError):
            ledger.record(value, SUPPLIER)


def test_no_business_amount_cap_and_decimal_exactness(ledger):
    event = ledger.record(body(amount='999999999999999999999999999999999999.99', sign='-'), SUPPLIER)
    assert event['points_delta'] == '-999999999999999999999999999999999999.99'
    assert ledger.record(body(amount='0001.2', request_id='request-00000002'), SUPPLIER)['amount'] == '1.20'


def test_request_idempotence_and_conflict_survive_reopen(ledger):
    original = ledger.record(body(), SUPPLIER)
    reopened = ScoreAdjustments(ledger.store, today='2026-11-20')
    assert reopened.record(body(), dict(SUPPLIER, owner='其他负责人')) == original
    for changes in [{'amount': '2.00'}, {'sign': '-'}, {'reason': '不同理由'}, {'kind': 'fine'}]:
        with pytest.raises(ValueError, match='冲突'):
            reopened.record(body(**changes), SUPPLIER)
    assert ledger.events() == [original]


def test_concurrent_same_key_is_one_event(ledger):
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(lambda _: ledger.record(body(), SUPPLIER), range(8)))
    assert len({v['id'] for v in values}) == 1
    assert len(ledger.events()) == 1


@pytest.mark.parametrize('kind,sign,points,fine', [
    ('points', '+', '-1.25', '0.00'), ('points', '-', '1.25', '0.00'),
    ('fine', '+', '0.00', '-1.25'),
])
def test_void_appends_compensation_and_preserves_original(ledger, kind, sign, points, fine):
    original = ledger.record(body(kind=kind, sign=sign), SUPPLIER)
    voided = ledger.void(original['id'], '录入有误', 'void-request-0001')
    assert voided['target_id'] == original['id'] and voided['action'] == 'void'
    assert voided['points_delta'] == points and voided['fine_amount'] == fine
    assert voided['reason'] == '录入有误'
    assert ledger.events() == [original, voided]
    assert ledger.void(original['id'], '录入有误', 'void-request-0001') == voided
    with pytest.raises(ValueError, match='冲突'):
        ledger.void(original['id'], '另一理由', 'void-request-0001')
    with pytest.raises(ValueError):
        ledger.void(original['id'], '重复撤销', 'void-request-0002')
    with pytest.raises(ValueError):
        ledger.void(voided['id'], '撤销撤销', 'void-request-0003')


def test_void_validation_and_global_request_key(ledger):
    original = ledger.record(body(), SUPPLIER)
    for identity, reason, key in [('', '有误', 'void-request-0001'),
        ('missing', '有误', 'void-request-0001'), (original['id'], '', 'void-request-0001'),
        (original['id'], '有误', '短'), (original['id'], '有误', original['request_id'])]:
        with pytest.raises(ValueError):
            ledger.void(identity, reason, key)
    assert ledger.events() == [original]


def test_database_rejects_update_delete_and_results_are_detached(ledger):
    event = ledger.record(body(), SUPPLIER)
    ledger.events()[0]['reason'] = '尝试改写'
    assert ledger.events() == [event]
    for sql in ['UPDATE special_score_events SET reason=?', 'DELETE FROM special_score_events WHERE id=?']:
        with pytest.raises(sqlite3.IntegrityError):
            with ledger.store.connect() as conn:
                conn.execute(sql, ('尝试改写' if sql.startswith('UPDATE') else event['id'],))
    assert ledger.events() == [event]
