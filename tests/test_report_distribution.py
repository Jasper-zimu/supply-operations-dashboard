from copy import deepcopy

from app import report_distribution


def snapshot(feedback=True):
    metric = dict(status='current', numerator='8', denominator='10', rate=.8)
    supplier = dict(
        supplier_no='A01', supplier='测试供应商', current_score=90,
        daily=[dict(date='2026-11-20', metrics={
            'shortage': dict(metric, numerator='2', rate=.2),
            'late': metric,
        })],
        weeks=[dict(week_start='2026-11-16', end='2026-11-22',
                    metrics={'shortage': dict(metric, numerator='2', rate=.2), 'late': metric},
                    feedback_score='3')],
        events=[dict(day='2026-11-20', kind='daily', metric='shortage', opening=100,
                     closing=99, applied_delta=-1, components=[]),
                dict(day='2026-11-22', kind='weekly', metric='weekly', opening=99,
                     closing=90, applied_delta=-9, components=[])],
        feedback=[],
    )
    return dict(publication_version='test-version', supplier_assessment=dict(
        asof='2026-12-01', start_date='2026-11-20', rule_version='test-rule',
        suppliers=[supplier], feedback_periods=[dict(start='2026-11-16', end='2026-11-22', id='test-feedback')] if feedback else []))


def test_no_feedback_leaves_week_waiting(tmp_path):
    answer = report_distribution.build_report(tmp_path, snapshot(False), 'weekly', '2026-11-22')
    assert answer['status'] == 'waiting'
    assert answer['reason'] == '暂无周报数据'
    assert answer['suppliers'] == []


def test_report_uses_same_day_score_and_only_requested_metrics(monkeypatch, tmp_path):
    s = snapshot()
    row = s['supplier_assessment']['suppliers'][0]['daily'][0]['metrics']
    row['late'] = dict(row['late'], source_result_ids=['late-1'])
    row['shortage'] = dict(row['shortage'], source_result_ids=['short-1'])
    monkeypatch.setattr(report_distribution, '_read_details', lambda *args, **kwargs: ({
        ('2026-11-20', 'shortage'): dict(result_id='short-1', facts={'A01': dict(audit=dict(
            original_denominator=10, effective_total_shortage=4, denominator_fallback=False))}, details={}),
        ('2026-11-20', 'late'): dict(result_id='late-1', facts={'A01': dict(audit=dict(
            timeout_count=2, delayed_count=0))}, details={}),
    }))
    answer = report_distribution.build_report(tmp_path, s, 'daily', '2026-11-20')
    assert answer['status'] == 'ready'
    supplier = answer['suppliers'][0]
    assert supplier['summary']['当前剩余分数'] == 99
    assert supplier['summary']['缺品sku数'] == 4
    assert supplier['summary']['准时发货率'] == .8
    assert '退款' not in str(supplier)


def test_week_uses_published_period_balances(monkeypatch, tmp_path):
    s = snapshot()
    supplier = s['supplier_assessment']['suppliers'][0]
    for day in ('2026-11-21', '2026-11-22'):
        supplier['daily'].append(dict(deepcopy(supplier['daily'][0]), date=day))
    details = {}
    for row in supplier['daily']:
        for metric, value in row['metrics'].items():
            version = row['date'] + metric
            value['source_result_ids'] = [version]
            details[row['date'], metric] = dict(result_id=version, facts={}, details={})
    from app import weekly_shipping
    before = report_distribution.build_report(tmp_path, s, 'weekly', '2026-11-20')
    assert before['status'] == 'waiting' and before['suppliers'] == []
    refresh = dict(version='fresh', weeks={'2026-11-16':dict(end='2026-11-22',version='week-fresh')})
    s['supplier_assessment']['shipping_refresh'] = refresh
    monkeypatch.setattr(weekly_shipping,'read_refresh',lambda _:refresh)
    monkeypatch.setattr(report_distribution, '_read_details', lambda *args, **kwargs: details)
    answer = report_distribution.build_report(tmp_path, s, 'weekly', '2026-11-20')
    assert answer['status'] == 'ready'
    assert answer['start'] == '2026-11-16'
    report = answer['suppliers'][0]
    assert report['summary']['上周期分数'] == 100
    assert report['summary']['本周期分数'] == 90
    assert '本周积分变动：-10' in report['text']
    assert '积分变动' in report['details']



def test_available_feedback_and_missing_metric_stays_waiting(tmp_path):
    s = snapshot()
    s['supplier_assessment']['suppliers'][0]['daily'][0]['metrics'].pop('late')
    answer = report_distribution.build_report(tmp_path, s, 'weekly', '2026-11-22')
    assert answer['status'] == 'waiting' and answer['suppliers'] == []


def test_raw_shortage_rows_are_supplier_scoped_and_match_count(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    import pytest

    path = tmp_path / 'shortage.parquet'
    pq.write_table(pa.Table.from_pylist([
        {'identity': 'partner', 'supplier_no': 'A01', '牵牛花sku': '011',
         '计划状态说明': '库存不足', '门店名称': '测试门店'},
        {'identity': 'partner', 'supplier_no': 'A01', '牵牛花sku': '012',
         '计划状态说明': '起批量不为1', '门店名称': '测试门店'},
        {'identity': 'partner', 'supplier_no': 'B01', '牵牛花sku': '099',
         '计划状态说明': '库存不足', '门店名称': '另一家门店'},
    ]), path)
    rows = report_distribution._detail_rows(path, 'shortage', '2026-11-20', '2026-11-19',
                                           {'A01': {'skus': ['011']}})
    assert set(rows) == {'A01'} and len(rows['A01']) == 1
    assert rows['A01'][0][2:5] == ['A01', '011', '库存不足']
    with pytest.raises(report_distribution.ReportPending):
        report_distribution._detail_rows(path, 'shortage', '2026-11-20', '2026-11-19',
                                         {'A01': {'skus': ['012']}})


def test_report_details_apply_dated_shortage_revocations(tmp_path, monkeypatch):
    from datetime import date
    import json
    import sqlite3
    import pyarrow as pa
    import pyarrow.parquet as pq

    day, business = '2026-12-07', '2026-12-06'
    shortage = tmp_path / 'shortage.parquet'
    pq.write_table(pa.Table.from_pylist([
        {'identity': 'partner', 'supplier_no': 'A01', '牵牛花sku': '011',
         '计划状态说明': '库存不足'},
        {'identity': 'partner', 'supplier_no': 'A01', '牵牛花sku': '012',
         '计划状态说明': '库存不足'},
        {'identity': 'partner', 'supplier_no': 'A01', '牵牛花sku': '012',
         '计划状态说明': 'SKU信息不存在'},
        {'identity': 'partner', 'supplier_no': 'B01', '牵牛花sku': '011',
         '计划状态说明': '库存不足'},
    ]), shortage)
    shipping = tmp_path / 'shipping.parquet'
    pq.write_table(pa.table({name: pa.array([], type=pa.string()) for name in
                             ('supplier_no', 'identity', 'mtSku', '备注状态', '渠道订单编号', '采购渠道')}), shipping)
    with sqlite3.connect(tmp_path / 'results.sqlite3') as connection:
        connection.execute('CREATE TABLE results(id, business_date, data)')
        connection.executemany('INSERT INTO results VALUES (?,?,?)', [
            ('shortage', business, json.dumps({'details': {'web_shortage': str(shortage)}})),
            ('shipping', '2026-12-04', json.dumps({'details': {'timeliness_orders': str(shipping)},
                                                  'provenance': {'timeliness_basis': 'shipping48h_daily'}})),
        ])
        connection.execute('CREATE TABLE shortage_revocations(id, payload, created_at)')
        connection.executemany('INSERT INTO shortage_revocations VALUES (?,?,?)', [
            ('current', json.dumps(dict(supplier_no='A01', start=business, end=business,
                                        sku='', category='库存不足')), day),
            ('expired', json.dumps(dict(supplier_no='B01', start='2026-12-05', end='2026-12-05',
                                        sku='011', category='')), day),
        ])
    facts = [('shortage', date.fromisoformat(day), [
        {'supplier_no': 'A01', 'skus': ['012']}, {'supplier_no': 'B01', 'skus': ['011']},
    ]), ('late', date.fromisoformat(day), [])]
    sources = {day: {'shortage': {'business_date': business, 'source_result_id': 'shortage'},
                     'late': {'business_date': '2026-12-04', 'source_result_id': 'shipping'}}}
    monkeypatch.setattr(report_distribution, 'read_local_facts',
                        lambda *args, **kwargs: (facts, {'batch_sources': sources}))
    report = report_distribution._read_details(tmp_path, [day], day)[day, 'shortage']['details']
    assert [row[3:5] for row in report['A01']] == [['012', 'SKU信息不存在']]
    assert [row[3:5] for row in report['B01']] == [['011', '库存不足']]


def test_shortage_attachment_enriches_product_and_omits_only_empty_purchase_columns(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from openpyxl import Workbook
    from app.inputs import fingerprint

    master = tmp_path / 'master.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.append(['SKU编码', '商品名称', '规格名称'])
    sheet.append(['00011', '测试商品', '500g'])
    sheet.append(['00012', '另一个商品', '白色'])
    book.save(master)
    book.close()

    path = tmp_path / 'shortage.parquet'
    pq.write_table(pa.Table.from_pylist([
        {'identity': 'partner', 'supplier_no': 'A01', '牵牛花sku': '00011',
         '计划状态说明': '库存不足', '采购spu': ' ', '采购sku': '0042'},
        {'identity': 'partner', 'supplier_no': 'A01', '牵牛花sku': '00012',
         '计划状态说明': '库存不足', '采购spu': None, '采购sku': ''},
    ]), path)
    data = {'provenance': {'files': [fingerprint(master, 'master')]}}
    catalog = report_distribution._shortage_product_catalog(data)
    rows = report_distribution._detail_rows(path, 'shortage', '2026-11-20', '2026-11-19',
                                            {'A01': {'skus': ['00011', '00012']}}, products=catalog)
    table = report_distribution._shortage_table(rows['A01'])
    first = dict(zip(table['headers'], table['rows'][0]))
    assert first['商品名称'] == '测试商品'
    assert first['商品规格'] == '500g'
    assert first['采购sku'] == '0042'
    assert '采购spu' not in table['headers']
    assert '计划状态说明' not in table['headers']
    empty = report_distribution._shortage_table([])
    assert '采购spu' not in empty['headers'] and '采购sku' not in empty['headers']


def test_shipping_attachment_keeps_amount_status_and_omits_amount_basis():
    assert '金额依据' not in report_distribution.SHIPPING_HEADERS
    assert 'SKU净实付金额' in report_distribution.SHIPPING_HEADERS
    assert '金额状态' in report_distribution.SHIPPING_HEADERS



def test_weekly_feedback_reads_published_revision_without_flattening_or_mixing_suppliers(tmp_path):
    import json
    import sqlite3

    start, end = '2026-11-23', '2026-11-29'
    voice = '第一条现象\n' + '细节' * 270 + '\n手机号：13800138000'
    published_period = dict(id='revision-1', start=start, end=end)
    suppliers = [
        dict(supplier_no='A01', feedback=[dict(id='revision-1:A01', start=start, end=end, score='1',
            details=[dict(product='测试品', spu='1889205197659246626', content='内容仅在本机核查')])]),
        dict(supplier_no='B01', feedback=[]),
    ]
    def payload(text):
        return json.dumps(dict(scores=[dict(code='A01', score='1'), dict(code='B01', score='3')],
            examples=[dict(code='A01', raw={'商品名称': '测试品', 'SPU': '1889205197659246626', '反馈内容': text}),
                      dict(code='B01', raw={'商品名称': '另一商品', 'SPU': '0002', '反馈内容': '另一家原声'})]))
    with sqlite3.connect(tmp_path / 'results.sqlite3') as db:
        db.execute('create table feedback_versions(id,kind,start,end,payload)')
        db.executemany('insert into feedback_versions values (?,?,?,?,?)', [
            ('revision-1', 'period', start, end, payload(voice)),
            ('revision-2', 'period', start, end, payload('未发布的更正')),
        ])
    assert report_distribution._weekly_feedback_rows(tmp_path, published_period, suppliers) == {
        'A01': [[start + ' 至 ' + end, 'A01', '测试品', '1889205197659246626',
                 voice.replace('13800138000', '【手机号已隐去】')]],
    }

