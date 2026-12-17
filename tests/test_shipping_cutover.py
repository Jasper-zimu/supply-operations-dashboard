from datetime import date
from pathlib import Path

import pyarrow.parquet as pq

from app.scoring_policy import project_supplier
from app.storage import ResultStore
from app.timeliness import calculate_timeliness
from test_pickup_timeliness import setup


def test_shipping_basis_uses_robot_evidence_and_excludes_whole_orders(tmp_path):
    inputs = setup(tmp_path, [
        {'渠道订单编号': 'pickup-first', '发货时间': '2026-10-23', '揽收时间': '2026-10-21'},
        {'渠道订单编号': 'sign', '快递签收时间': '2026-10-22'},
        {'渠道订单编号': 'none'},
        {'渠道订单编号': 'partial', '订单状态': '部分退款', '发货时间': '2026-10-21'},
        {'渠道订单编号': 'cancel', '发货时间': '2026-10-21'},
        {'渠道订单编号': 'cancel', 'mtSku': 'other', '订单状态': '全额退款'},
        {'渠道订单编号': 'pickup-late', '揽收时间': '2026-10-23'},
    ])
    value = calculate_timeliness(inputs, tmp_path/'result', assessment_basis='shipping48h_daily')
    rows = pq.read_table(value['details']['timeliness_orders']).to_pylist()
    assert {r['渠道订单编号']: r['备注状态'] for r in rows} == {
        'pickup-first': '准时发货', 'sign': '准时发货', 'none': '延迟未发',
        'partial': '准时发货', 'pickup-late': '超时发货',
    }
    assert value['provenance']['timeliness_basis'] == 'shipping48h_daily'


def test_formal_shipping_version_is_preferred_in_approved_period(tmp_path):
    store = ResultStore(tmp_path/'results.sqlite3')
    mapping_id = store.save_mapping({})
    day = '2026-11-17'
    former = store.save_result('timeliness', day, {}, mapping_id, 'old', {})
    result = dict(business_date=day, provenance=dict(timeliness_basis='shipping48h_daily',
                  observation_date='2026-11-20', engine_version='timeliness-shipping48h-daily-20261201.1'))
    new = store.save_result('timeliness', day, result, mapping_id,
                            result['provenance']['engine_version'], {}, correction=True)
    assert store.get_result('timeliness', day)['id'] == new
    assert store.get_result('timeliness', day, former)['id'] == former


def test_refund_events_do_not_affect_balance():
    day = date(2026, 11, 20)
    value = project_supplier('A', [('refund', day, [dict(supplier='A', skus=['1','2','3'])])], day)
    assert value['events'] == []
    assert value['score'] == 100

