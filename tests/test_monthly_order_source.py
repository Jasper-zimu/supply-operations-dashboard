import importlib,json
from pathlib import Path
import pytest
from tests.test_shortage import book

HEADERS=['mtSku','支付时间','采购渠道','支付状态','订单状态','发货时间','供应商名称','渠道订单编号','订单商品实际补货数','采购成本/元','下单时间','退款单号','退款状态','退款金额/元','退款时间','退款数量','整单实付/元']

def source(tmp_path):
    p=tmp_path/'orders.xlsx'
    rows=[['A','2026-10-01 10:00:00','1688','先款已支付','已发货','2026-10-02 10:00:00','甲店','o1','1','10','2026-10-01 09:00:00','r1\nr2','退款成功\n退款失败','1\n2','2026-10-02 11:00:00\n2026-10-02 12:00:00','1\n1','10'],
          ['B','2026-10-02 10:00:00','PDD','先款已支付','下单待发货','','乙店','o2','2','5','2026-10-01 23:00:00','','','','','','10'],
          ['C','2026-09-30 10:00:00','1688','先款已支付','已发货','2026-10-01','甲店','old','1','1','2026-09-29','','','','','','1']]
    book(p,{'一': [HEADERS]+rows[:2],'二':[HEADERS]+rows[2:]});return p

def test_payment_partition_preserves_raw_order_and_multiline_values(tmp_path):
    m=importlib.import_module('app.monthly_order_source');p=source(tmp_path)
    result=m.partition_orders(p,tmp_path/'db.sqlite3','2026-10-01','2026-10-31','支付时间')
    assert result['selected_rows']==2 and result['outside_rows']==1
    view=m.make_view(result,'2026-10-01',tmp_path/'view.json')
    rows=list(m.view_rows(view,required=['mtSku','退款金额/元'],optional=['退款单号']))
    assert rows[0]['退款金额/元']=='1\n2' and rows[0]['退款单号']=='r1\nr2'
    assert rows[0]['_source_sheet']=='一' and rows[0]['_source_row']==2
    assert rows[0]['mtSku']=='A' and len(rows)==1

def test_channel_order_date_partition_is_separate_from_payment_date(tmp_path):
    m=importlib.import_module('app.monthly_order_source');r=m.partition_orders(source(tmp_path),tmp_path/'db.sqlite3','2026-10-01','2026-10-31','下单时间')
    view=m.make_view(r,'2026-10-01',tmp_path/'view.json')
    assert [x['mtSku'] for x in m.view_rows(view,required=['mtSku'])]==['A','B']

def test_invalid_channel_order_date_affects_procurement_for_both_local_aliases(tmp_path):
    m = importlib.import_module('app.monthly_order_source')
    path = tmp_path / 'local.xlsx'
    book(path, {'订单': [
        ['mtSku', '采购渠道', '支付状态', '订单状态', '下单时间'],
        ['A', 'xianxia', '未支付', '下单待发货', '无效日期'],
        ['B', '本地线下', '未支付', '未款已发货', '无效日期'],
        ['C', '本地线下', '未支付', '手动取消订单', '无效日期'],
        ['D', 'PDD', '先款已支付', '下单待发货', '无效日期'],
    ]})
    result = m.partition_orders(path, tmp_path / 'db.sqlite3', '2026-11-01', '2026-11-30', '下单时间')
    assert result['invalid_date_metric_counts'] == {'procurement': 2}
    assert [item['row']['mtSku'] for item in result['invalid_date_examples']] == ['A', 'B']

def test_changed_database_cannot_be_read_under_old_view_receipt(tmp_path):
    m=importlib.import_module('app.monthly_order_source');r=m.partition_orders(source(tmp_path),tmp_path/'db.sqlite3','2026-10-01','2026-10-31','支付时间');view=m.make_view(r,'2026-10-01',tmp_path/'view.json')
    with open(tmp_path/'db.sqlite3','ab') as f:f.write(b'changed')
    with pytest.raises(ValueError,match='分区'):list(m.view_rows(view,required=['mtSku']))

def test_existing_timeliness_engine_uses_partition_without_formula_change(tmp_path):
    m=importlib.import_module('app.monthly_order_source');p=source(tmp_path);r=m.partition_orders(p,tmp_path/'db.sqlite3','2026-10-01','2026-10-31','支付时间');view=m.make_view(r,'2026-10-01',tmp_path/'view.json')
    from app.timeliness import calculate_timeliness
    mapping=tmp_path/'mapping.xlsx';book(mapping,{'供应商映射':[['供应商名称','代号','所属供应商编码','负责人','合作状态'],['甲店','XNS-1','XNS-1','月负责人','合作中']]})
    a=dict(business_date='2026-10-01',observation_date='2026-11-07',mapping_date='2026-11-07',mapping_path=str(mapping),orders_path=str(p))
    original=calculate_timeliness(a,tmp_path/'original',assessment_basis='legacy_daily')
    actual=calculate_timeliness({**a,'orders_path':str(view)},tmp_path/'monthly',reader=m.view_rows,header_reader=m.view_headers,assessment_basis='legacy_daily')
    assert original['metrics']==actual['metrics'] and original['supplier_rows']==actual['supplier_rows']

def test_view_headers_cannot_be_changed_under_same_partition_signature(tmp_path):
    m=importlib.import_module('app.monthly_order_source');r=m.partition_orders(source(tmp_path),tmp_path/'db.sqlite3','2026-10-01','2026-10-31','支付时间');view=m.make_view(r,'2026-10-01',tmp_path/'view.json')
    payload=json.loads(view.read_text(encoding='utf-8'));payload['headers'].append('伪造字段');view.write_text(json.dumps(payload),encoding='utf-8')
    with pytest.raises(ValueError,match='分区'):m.view_headers(view)

def test_cross_payment_day_web_key_conflict_is_recorded_without_picking_a_date(tmp_path):
    from openpyxl import load_workbook
    m=importlib.import_module('app.monthly_order_source');path=source(tmp_path);w=load_workbook(path)
    ws=w['一'];copy=[c.value for c in ws[2]];copy[HEADERS.index('支付时间')]='2026-10-02 10:00:00';ws.append(copy);w.save(path);w.close()
    r=m.partition_orders(path,tmp_path/'db.sqlite3','2026-10-01','2026-10-31','支付时间')
    assert r['selected_rows']==3 and r['payment_date_conflict_count']==1
    assert r['payment_date_conflicts'][0]['order_no']=='o1'
    assert r['payment_date_conflicts'][0]['business_days']==['2026-10-01','2026-10-02']
