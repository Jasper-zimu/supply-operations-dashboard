import importlib
import pytest
from tests.test_shortage import book
from tests.test_monthly_order_source import HEADERS
from app.monthly_order_source import partition_orders

def partition(tmp_path,rows):
    path=tmp_path/'payment.xlsx';book(path,{'订单':[HEADERS]+[[r.get(k,'') for k in HEADERS] for r in rows]})
    return partition_orders(path,tmp_path/'partition.sqlite3','2026-10-01','2026-10-31','支付时间')

def row(sku,cost,paid='175.59',**kwargs):
    return {'mtSku':sku,'采购渠道':'1688','渠道订单编号':'LONG-ORDER-12345678901234567890','支付时间':'2026-10-01 10:00:00','支付状态':'先款已支付','订单状态':'已发货','供应商名称':'甲','订单商品实际补货数':'1','采购成本/元':cost,'整单实付/元':paid,**kwargs}

def late(sku='A'):
    return {'channel':'1688','order_no':'LONG-ORDER-12345678901234567890','sku':sku,'supplier_no':'XNS-1'}

def test_late_paid_basis_uses_entire_order_weights_then_sku_refunds(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    rows=[row('A','100',**{'退款单号':'r1\nr2','退款状态':'退款成功\n退款成功','退款金额/元':'6\n4','退款数量':'1\n1','退款时间':'2026-10-03\n2026-10-04'}),row('B','76.06')]
    r=m.calculate_late_basis(partition(tmp_path,rows),[late()])
    assert r['by_supplier']['XNS-1']['amount']=='89.73'
    assert sum(__import__('decimal').Decimal(x['allocated']) for x in r['allocations'])==__import__('decimal').Decimal('175.59')
    assert len(r['allocations'])==2 and not r['issues']

def test_fully_refunded_other_sku_remains_in_entire_order_allocation(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    rows=[row('A','100','200'),row('B','100','200',**{'支付状态':'全额退款','订单状态':'全额退款','退款单号':'r1','退款状态':'退款成功','退款金额/元':'100','退款数量':'1','退款时间':'2026-10-03'})]
    assert m.calculate_late_basis(partition(tmp_path,rows),[late()])['by_supplier']['XNS-1']['amount']=='100'

def test_excess_refund_is_a_nonblocking_traceable_adjustment(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    rows=[row('A','100','90',**{'退款单号':'r1','退款状态':'退款成功','退款金额/元':'100','退款数量':'1','退款时间':'2026-10-03'})]
    r=m.calculate_late_basis(partition(tmp_path,rows),[late()])
    assert r['complete'] and not r['issues']
    assert r['by_supplier']['XNS-1']['amount']=='0'
    assert len(r['adjustments'])==1
    adjustment=r['adjustments'][0]
    assert adjustment['sku']=='A' and adjustment['supplier_no']=='XNS-1'
    assert adjustment['allocated']=='90' and adjustment['successful_refund']=='100'
    assert adjustment['net']=='0' and adjustment['refund_excess']=='10'
    assert r['allocations'][0]['refund_excess']=='10'

def test_zero_paid_and_zero_weights_have_complete_zero_basis(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    r=m.calculate_late_basis(partition(tmp_path,[row('A','0','0'),row('B','0','0')]),[late()])
    assert r['complete'] and not r['issues'] and not r['adjustments']
    assert r['by_supplier']['XNS-1']['amount']=='0'
    assert all(x['allocated']=='0' and x['net']=='0' and x['refund_excess']=='0' for x in r['allocations'])

def test_positive_paid_with_zero_weights_blocks_basis(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    r=m.calculate_late_basis(partition(tmp_path,[row('A','0','1')]),[late()])
    assert not r['complete'] and r['issues']
    assert r['by_supplier']['XNS-1']['amount'] is None

def test_conflicting_paid_copies_still_block_basis(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    rows=[row('A','100','100'),row('B','100','101')]
    r=m.calculate_late_basis(partition(tmp_path,rows),[late()])
    assert r['by_supplier']['XNS-1']['amount'] is None and r['issues']

def test_missing_paid_still_blocks_basis(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    rows=[row('A','100','')]
    r=m.calculate_late_basis(partition(tmp_path,rows),[late()])
    assert r['by_supplier']['XNS-1']['amount'] is None and r['issues']

def test_other_sku_excess_refund_does_not_reduce_late_sku_basis(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    rows=[row('A','1','90'),row('B','1','90',**{'退款单号':'r1','退款状态':'退款成功','退款金额/元':'100','退款数量':'1','退款时间':'2026-10-03'})]
    r=m.calculate_late_basis(partition(tmp_path,rows),[late()])
    assert r['complete'] and r['by_supplier']['XNS-1']['amount']=='45'
    assert len(r['adjustments'])==1
    assert r['adjustments'][0]['sku']=='B' and r['adjustments'][0]['refund_excess']=='55'
    assert r['adjustments'][0]['is_late'] is False

@pytest.mark.parametrize('change',[
    {'订单商品实际补货数':''},
    {'采购成本/元':''},
])
def test_missing_weight_input_is_not_treated_as_zero(tmp_path,change):
    m=importlib.import_module('app.monthly_late_basis')
    r=m.calculate_late_basis(partition(tmp_path,[row('A','0','0',**change)]),[late()])
    assert not r['complete'] and r['issues'] and not r['adjustments']
    assert r['by_supplier']['XNS-1']['amount'] is None

def test_conflicting_weight_copies_still_block_basis(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    r=m.calculate_late_basis(partition(tmp_path,[row('A','1','0'),row('A','2','0')]),[late()])
    assert not r['complete'] and r['issues']
    assert r['by_supplier']['XNS-1']['amount'] is None

def test_conflicting_refund_copies_still_block_basis(tmp_path):
    m=importlib.import_module('app.monthly_late_basis')
    refund={'退款单号':'r1','退款状态':'退款成功','退款金额/元':'100','退款数量':'1','退款时间':'2026-10-03'}
    rows=[row('A','1','90',**refund),row('A','1','90',**dict(refund,**{'退款金额/元':'101'}))]
    r=m.calculate_late_basis(partition(tmp_path,rows),[late()])
    assert not r['complete'] and r['issues']
    assert r['by_supplier']['XNS-1']['amount'] is None
