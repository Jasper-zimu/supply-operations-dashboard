from pathlib import Path

import pyarrow.parquet as pq
import pytest
from openpyxl import Workbook

from app.timeliness import calculate_timeliness


BASE = {'mtSku': 'sku', '支付时间': '2026-10-20 10:00:00', '采购渠道': 'PDD',
        '支付状态': '先款已支付', '订单状态': '下单待发货', '供应商名称': '甲',
        '渠道订单编号': 'order', '发货时间': '', '揽收时间': '', '退款状态': ''}


def setup(tmp_path, rows, omit=()):
    book = Workbook(); sheet = book.active; sheet.title = '供应商'
    sheet.append(['供应商名称', '代号', '负责人']); sheet.append(['甲', 'A', '张'])
    book.save(tmp_path / 'mapping.xlsx')
    headers = [k for k in BASE if k not in omit]
    headers += ['物流单号', '快递签收时间', '门店收货时间']
    book = Workbook(); sheet = book.active; sheet.append(headers)
    for changes in rows:
        row = {**BASE, **changes}
        sheet.append([row.get(k, '') for k in headers])
    book.save(tmp_path / 'orders.xlsx')
    return dict(business_date='2026-10-20', observation_date='2026-10-23',
                mapping_date='2026-10-20', orders_path=str(tmp_path / 'orders.xlsx'),
                mapping_path=str(tmp_path / 'mapping.xlsx'))


def result(tmp_path, rows, omit=(), **kwargs):
    inputs = setup(tmp_path, rows, omit)
    data = calculate_timeliness(inputs, tmp_path / 'out', ['sku'], **kwargs)
    metric = next(m for m in data['metrics'] if m['key'] == 'timeliness')
    detail = pq.read_table(data['details']['timeliness_orders']).to_pylist()
    return data, metric, detail


@pytest.mark.parametrize('pickup,shipping,expected', [
    ('2026-10-20 10:00:00', '', '准时发货'),
    ('2026-10-22 10:00:00', '', '准时发货'),
    ('2026-10-22 10:00:01', '2026-10-20 11:00:00', '超时发货'),
    ('2026-10-21 10:00:00', '2026-10-23 10:00:00', '准时发货'),
    ('2026-10-20 09:59:59', '2026-10-20 11:00:00', '延迟未发'),
    ('2026-10-24 00:00:00', '', '延迟未发'),
    ('bad', '2026-10-20 11:00:00', '延迟未发'),
    ('', '2026-10-20 11:00:00', '延迟未发'),
])
def test_default_uses_only_valid_48h_pickup(tmp_path, pickup, shipping, expected):
    data, metric, detail = result(tmp_path, [{'揽收时间': pickup, '发货时间': shipping,
        '物流单号': '123', '快递签收时间': '2026-10-21', '门店收货时间': '2026-10-21'}])
    assert detail[0]['备注状态'] == expected
    assert metric['numerator'] == int(expected == '准时发货')
    assert metric['denominator'] == 1
    assert metric['label'] == '准时揽收率'
    assert data['provenance']['timeliness_basis'] == 'pickup48h'
    assert data['provenance']['engine_version'] == 'timeliness-pickup48h-20261118.2'


def test_shipping_column_is_optional_when_pickup_exists(tmp_path):
    _, metric, _ = result(tmp_path, [{'揽收时间': '2026-10-21'}], omit=['发货时间'])
    assert metric['numerator'] == 1


def test_missing_pickup_column_blocks(tmp_path):
    inputs = setup(tmp_path, [{}], omit=['揽收时间'])
    with pytest.raises(ValueError, match='揽收时间'):
        calculate_timeliness(inputs, tmp_path / 'out')


def test_duplicates_use_earliest_valid_pickup_and_stable_source_ties(tmp_path):
    _, metric, details = result(tmp_path, [
        {'发货时间': '2026-10-20 10:01:00', '揽收时间': '2026-10-20 09:00:00'},
        {'发货时间': '2026-10-20 11:00:00', '揽收时间': '2026-10-22 10:00:01'},
        {'发货时间': '2026-10-23 10:00:00', '揽收时间': '2026-10-21 10:00:00'},
        {'发货时间': '2026-10-20 12:00:00', '揽收时间': '2026-10-21 10:00:00'},
    ])
    assert metric['numerator'] == metric['denominator'] == 1
    assert details[0]['_source_row'] == 4
    assert details[0]['发货时间'] == '2026-10-23 10:00:00'
    assert '最早有效揽收' in details[0]['选行依据']


@pytest.mark.parametrize('status_field,status', [
    ('订单状态', '交易取消'), ('订单状态', '全额退款'),
    ('订单状态', '待支付'), ('订单状态', '待分享'), ('支付状态', '全额退款'),
])
def test_order_exclusion_applies_across_sku_and_duplicate_status_rows(tmp_path, status_field, status):
    _, metric, detail = result(tmp_path, [
        {'揽收时间': '2026-10-21'},
        {'mtSku': 'other', status_field: status},
        {'渠道订单编号': 'allowed', '揽收时间': '2026-10-21'},
    ])
    assert metric['numerator'] == metric['denominator'] == 1
    assert [r['渠道订单编号'] for r in detail] == ['allowed']


def test_partial_refunded_sku_is_retained_before_winner_selection(tmp_path):
    _, metric, detail = result(tmp_path, [
        {'揽收时间': '2026-10-21'},
        {'退款状态': '退款成功', '揽收时间': '2026-10-23'},
        {'mtSku': 'other', '揽收时间': '2026-10-21'},
        {'采购渠道': '1688', '揽收时间': '2026-10-21'},
        {'mtSku': ''}, {'渠道订单编号': ''},
        {'采购渠道': '本地线下'}, {'支付状态': '未支付', '渠道订单编号': 'unpaid'},
    ])
    assert metric['numerator'] == metric['denominator'] == 3
    assert {(r['采购渠道'], r['mtSku']) for r in detail} == {('PDD', 'sku'), ('PDD', 'other'), ('1688', 'sku')}


def test_explicit_shipping_assessment_retains_historical_formula(tmp_path):
    data, metric, detail = result(tmp_path, [
        {'发货时间': '2026-10-21', '揽收时间': '2026-10-23'},
    ], assessment=True, assessment_basis='shipping48h')
    assert metric['numerator'] == 1
    assert detail[0]['备注状态'] == '准时发货'
    assert data['provenance']['engine_version'] == 'timeliness-assessment-20261112.1'


def category_inputs(tmp_path, rows, categories, *, omit=()):
    inputs = setup(tmp_path, [{**row, '支付时间': '2026-11-17 10:00:00'} for row in rows], omit)
    master = Workbook(); sheet = master.active; sheet.title = 'master-item'
    sheet.append(['SKU编码', '美团闪购渠道一级类目'])
    for entry in categories:
        sheet.append(entry)
    master.save(tmp_path / 'master.xlsx')
    return dict(inputs, business_date='2026-11-17', observation_date='2026-11-20',
                mapping_date='2026-11-20', category_master_date='2026-11-20',
                category_master_path=str(tmp_path / 'master.xlsx'))


def test_category_exceptions_use_earliest_valid_shipping_with_same_rollup(tmp_path):
    categories = [('ice', '雪糕/冰淇淋/食用冰'), ('frozen', '速冻食品'), ('milk', '乳品'), ('other', '常温奶')]
    inputs = category_inputs(tmp_path, [
        {'mtSku': 'ice', '发货时间': '2026-11-19 10:00:01', '揽收时间': '2026-11-17 11:00:00'},
        {'mtSku': 'ice', '发货时间': '2026-11-19 10:00:00'},
        {'mtSku': 'frozen', '发货时间': '2026-11-20 10:00:00', '揽收时间': '2026-11-18 10:00:00'},
        {'mtSku': 'milk', '发货时间': '2026-11-17 09:59:59', '揽收时间': '2026-11-18 10:00:00'},
        {'mtSku': 'other', '发货时间': '2026-11-17 11:00:00', '揽收时间': '2026-11-19 10:00:01'},
        {'mtSku': 'unknown', '揽收时间': '2026-11-18 10:00:00'},
    ], categories)
    result = calculate_timeliness(inputs, tmp_path / 'out', ['ice'])
    detail = {r['mtSku']: r for r in pq.read_table(result['details']['timeliness_orders']).to_pylist()}
    assert {sku: row['备注状态'] for sku, row in detail.items()} == {
        'ice': '准时发货', 'frozen': '超时发货', 'milk': '延迟未发',
        'other': '超时发货', 'unknown': '准时发货',
    }
    assert detail['ice']['发货时间'] == '2026-11-19 10:00:00'
    assert detail['ice']['时效依据'] == '48H发货'
    assert detail['unknown']['时效依据'] == '48H揽收'
    metric = result['metrics'][0]
    assert (metric['label'], metric['numerator'], metric['denominator']) == ('准时揽收率', 2, 5)
    assert result['provenance']['category_master_date'] == '2026-11-20'
    assert result['provenance']['filter_counts']['未匹配一级类目的考核行数'] == 1


def test_mixed_rule_requires_dated_master_and_shipping_field_for_assessed_category(tmp_path):
    inputs = category_inputs(tmp_path, [{'mtSku': 'sku'}], [('sku', '乳品')], omit=['发货时间'])
    with pytest.raises(ValueError, match='发货时间'):
        calculate_timeliness(inputs, tmp_path / 'missing-shipping')
    with pytest.raises(ValueError, match='商品主档'):
        calculate_timeliness({**inputs, 'category_master_path': None}, tmp_path / 'missing-master')
    with pytest.raises(ValueError, match='商品主档日期'):
        calculate_timeliness({**inputs, 'category_master_date': '2026-11-19'}, tmp_path / 'wrong-day')


def test_mixed_rule_blocks_ambiguous_classification_for_assessed_sku(tmp_path):
    inputs = category_inputs(tmp_path, [{'mtSku': 'sku'}], [('sku', '乳品'), ('sku', '常温食品')])
    with pytest.raises(ValueError, match='一级类目.*冲突'):
        calculate_timeliness(inputs, tmp_path / 'out')


def test_confirmed_pickup_keeps_historical_version_and_requires_new_version_after_cutover():
    from app.pickup_history import confirmed_pickup
    from app.timeliness import PICKUP_RULE_VERSION

    assert confirmed_pickup({'business_date': '2026-11-16', 'provenance': {
        'timeliness_basis': 'pickup48h', 'pickup_rule_version': PICKUP_RULE_VERSION}})
    assert not confirmed_pickup({'business_date': '2026-11-17', 'provenance': {
        'timeliness_basis': 'pickup48h', 'pickup_rule_version': PICKUP_RULE_VERSION}})


def test_explicit_legacy_daily_keeps_tracking_number_fallback(tmp_path):
    data, metric, _ = result(tmp_path, [{'物流单号': '123'}], omit=['揽收时间'],
        assessment_basis='legacy_daily')
    assert metric['numerator'] == 1
    assert data['provenance']['engine_version'] == 'timeliness-20261028.1'




def test_json_partition_reader_and_optional_raw_columns_remain_compatible(tmp_path):
    from app.monthly_order_source import partition_orders, make_view, view_rows, view_headers
    inputs = setup(tmp_path, [{'揽收时间': '2026-10-21', '物流单号': 'kept'}])
    expected = calculate_timeliness(inputs, tmp_path / 'xlsx', ['sku'])
    partition = partition_orders(inputs['orders_path'], tmp_path / 'partition.sqlite3',
        '2026-10-20', '2026-10-20', '支付时间')
    view = make_view(partition, '2026-10-20', tmp_path / 'view.json')
    actual = calculate_timeliness({**inputs, 'orders_path': str(view)}, tmp_path / 'json', ['sku'],
        reader=view_rows, header_reader=view_headers)
    assert actual['metrics'] == expected['metrics']
    assert actual['supplier_rows'] == expected['supplier_rows']
    detail = pq.read_table(actual['details']['timeliness_orders']).to_pylist()
    assert 'kept' in detail[0]['原行JSON']


def test_pickup_observation_upper_bound_is_explicit_observation_date(tmp_path):
    inputs = setup(tmp_path, [{'揽收时间': '2026-10-24 12:00:00'}])
    inputs['observation_date'] = '2026-10-25'
    data = calculate_timeliness(inputs, tmp_path / 'out')
    details = pq.read_table(data['details']['timeliness_orders']).to_pylist()
    assert details[0]['备注状态'] == '超时发货'
    assert data['provenance']['reference_time'] == '2026-10-25 23:59:59'


def test_p0_keeps_payment_month_and_counts_unique_channel_order_sku(tmp_path):
    data, metric, detail = result(tmp_path, [
        {'揽收时间': '2026-10-21'}, {'揽收时间': '2026-10-22'},
        {'采购渠道': '1688', '揽收时间': '2026-10-21'},
    ])
    p0 = next(m for m in data['metrics'] if m['key'] == 'timeliness_p0')
    assert metric['denominator'] == p0['denominator'] == 2
    assert data['provenance']['p0_month'] == '2026-10'
    inputs = setup(tmp_path, [{}]); inputs['p0_month'] = '2026-09'
    with pytest.raises(ValueError, match='P0月份'):
        calculate_timeliness(inputs, tmp_path / 'bad')


def test_partial_successful_refund_keeps_pickup_assessment(tmp_path):
    _, metric, detail = result(tmp_path, [
        {'揽收时间': '2026-10-21', '退款状态': '退款成功'},
        {'mtSku': 'other', '揽收时间': '2026-10-23'},
    ])
    assert (metric['numerator'], metric['denominator']) == (1, 2)
    assert {r['mtSku'] for r in detail} == {'sku', 'other'}


def test_partial_refund_order_status_is_not_whole_order_exclusion(tmp_path):
    _, metric, detail = result(tmp_path, [
        {'揽收时间': '2026-10-21', '订单状态': '部分退款成功'},
        {'mtSku': 'other', '揽收时间': '2026-10-23'},
    ])
    assert (metric['numerator'], metric['denominator']) == (1, 2)
