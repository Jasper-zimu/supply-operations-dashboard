from decimal import Decimal as D
import pytest
from app.assessment_rules import merchant_reason,sku_deductions,week_changes,monthly_points,score_batch,penalties,allocate_paid,describe_rules

def test_merchant_shortage_reasons():
    for s in ('库存不足','sku信息不存在','sku不存在'):assert merchant_reason(s)
    assert not merchant_reason('起批量不为1')
    for s in ('强凑过高','起批金额','已删除','下架','售罄','链接失效','地址不配','查询为空','价格过高','标准成本不存在'):assert not merchant_reason(s)

def test_verified_mature_zero_business_is_no_reward_or_deduction():
    proof={k:{'complete':True,'mature':True,'numerator':0,'denominator':0} for k in ('shortage','timeliness','refund')}
    r=week_changes(None,None,None,5,rate_evidence=proof)
    assert r==dict(shortage=D(0),timeliness=D(0),refund=D(0),feedback=D(2))
    proof['shortage']['complete']=False;proof['timeliness']['mature']=False;proof['refund']['numerator']=1
    r=week_changes(None,None,None,None,rate_evidence=proof)
    assert all(v is None for v in r.values())

def test_zero_denominator_cannot_be_disguised_as_zero_percent_or_feedback_rule():
    proof={'shortage':{'complete':True,'mature':True,'numerator':0,'denominator':0}}
    with pytest.raises(ValueError,match='零分母'):week_changes(0,None,None,None,rate_evidence=proof)
    with pytest.raises(ValueError):week_changes(None,None,None,None,rate_evidence={'feedback':{'complete':True,'mature':True,'numerator':0,'denominator':0}})
    with pytest.raises(ValueError,match='比例'):
        week_changes('.001',None,None,None,rate_evidence={'shortage':{'complete':True,'mature':True,'numerator':1,'denominator':10}})

def test_sku_caps_plus_week_deductions_and_feedback_cap():
    assert sku_deductions(100,100,500)=={'shortage':D(15),'timeliness':D(15),'refund':D(10)}
    week=week_changes('.05','.97','.02','0')
    assert week=={'shortage':D(-5),'timeliness':D(-5),'refund':D(-5),'feedback':D(-5)}
    p=monthly_points(100,100,500,[week]*4)
    assert p['deductions']==D(110) and p['additions']==0
    good=week_changes('.009','.995','.005','4')
    assert monthly_points(0,0,0,[good]*5)['additions']==40
    assert monthly_points(None,0,0,[]) is None
    assert monthly_points(0,0,0,[week_changes(None,'.99','.01','3')]) is None

def test_score_batches_do_not_bank_excess_rewards():
    assert score_batch('100',2,0)['balance']==100
    assert score_batch('100',0,5)['balance']==95
    assert score_batch('1',0,5)['balance']==0
    assert describe_rules()['effective_date']=='2026-10-01'

@pytest.mark.parametrize('rate,amount',[('.01','0.00'),('.01001','225.00'),('.03','225.00'),('.03001','450.00'),('.05','450.00'),('.05001','900.00')])
def test_shortage_fine_thresholds(rate,amount):
    assert penalties(rate,'90000','.995','100','100',['3'])['shortage']==D(amount)

@pytest.mark.parametrize('score,amount',[('0','2000'),('.5','1000'),('1','1000'),('1.5','500'),('2','500'),('2.5','0'),('3','0'),('5','0')])
def test_feedback_exclusive_fines(score,amount):
    p=penalties('0','0','.994','100','100',[score])
    assert p['feedback']==D(amount) and p['timeliness']==10 and p['refund']==10
    assert penalties(None,'0','.995','0','0',None)['total'] is None

def test_feedback_fine_sums_weeks_not_month_score():
    assert penalties('0','0','1','0','0',['0','0','1','2'])['feedback']==5500

def test_month_fines_exempt_only_verified_mature_zero_business():
    proof={k:dict(complete=True,mature=True,numerator=0,denominator=0) for k in ('shortage','timeliness')}
    r=penalties(None,None,None,None,'0',[],rate_evidence=proof)
    assert r['shortage']==0 and r['timeliness']==0 and r['total']==0
    for field,value in [('complete',False),('mature',False),('numerator',1)]:
        bad={k:dict(v) for k,v in proof.items()};bad['shortage'][field]=value
        assert penalties(None,None,None,None,'0',[],rate_evidence=bad)['shortage'] is None
    assert penalties(None,0,None,0,'0',[])['shortage'] is None
    with pytest.raises(ValueError,match='零分母'):
        penalties(0,0,None,0,0,[],rate_evidence=proof)

@pytest.mark.parametrize('bad',['-1','not-an-amount','NaN'])
def test_exempt_timely_rate_does_not_hide_invalid_amount(bad):
    with pytest.raises(ValueError):penalties('0','0','1',bad,'0',['3'])

def test_rule_api_readonly_protected(tmp_path):
    from fastapi.testclient import TestClient
    from app.server import create_app
    with TestClient(create_app(tmp_path),base_url='http://127.0.0.1') as c:
        assert c.get('/api/assessment-rules').status_code==401
        c.headers['x-dashboard-token']=c.app.state.token
        r=c.get('/api/assessment-rules');assert r.status_code==200
        assert r.json()['merchant_reasons']==['库存不足','sku信息不存在']
        assert r.json()['non_merchant_shortage_reasons']==['起批量不为1']
        assert c.app.state.store.list_results()==[]

def test_allocation_has_exact_order_total_and_only_sku_refunds():
    p=allocate_paid('175.59',{'a':'100','b':'76.06'},{'a':'1'})
    assert sum(x['allocated'] for x in p.values())==D('175.59')
    assert p['a']['net']==p['a']['allocated']-1
    assert allocate_paid('.01',{'b':1,'a':1},{})['a']['allocated']==D('.01')
    with pytest.raises(ValueError):allocate_paid('1',{'a':0},{})
    with pytest.raises(ValueError):sku_deductions(-1,0,0)

def test_excess_refund_preserves_original_and_floors_net_at_zero():
    p=allocate_paid('90',{'a':'1'},{'a':'100'})
    assert p['a']==dict(allocated=D('90'),successful_refund=D('100'),net=D('0'),refund_excess=D('10'))

def test_zero_paid_and_zero_weights_allocate_explicit_zero_per_sku():
    p=allocate_paid('0',{'a':'0','b':'0'},{'a':'2'})
    assert p['a']==dict(allocated=D('0'),successful_refund=D('2'),net=D('0'),refund_excess=D('2'))
    assert p['b']==dict(allocated=D('0'),successful_refund=D('0'),net=D('0'),refund_excess=D('0'))

def test_positive_paid_and_zero_weights_still_require_investigation():
    with pytest.raises(ValueError,match='不能分摊'):allocate_paid('1',{'a':0,'b':0},{})

def test_refund_floor_keeps_largest_remainder_order_conservation():
    p=allocate_paid('.02',{'c':1,'b':1,'a':1},{'a':'.03'})
    assert {k:v['allocated'] for k,v in p.items()}=={'a':D('.01'),'b':D('.01'),'c':D('0')}
    assert sum(v['allocated'] for v in p.values())==D('.02')
    assert p['a']['refund_excess']==D('.02') and p['b']['refund_excess']==0

def test_total_fines_includes_manual_without_treating_missing_as_zero():
    from app.assessment_rules import combined_fines
    core={'shortage':1,'timeliness':2,'refund':3,'feedback':4,'total':10}
    assert combined_fines(core,1000)['total']==1010
    assert combined_fines(core,None)['total'] is None
    core['refund']=None
    assert combined_fines(core,1000)['total'] is None

def test_redline_is_not_calculated_by_board():
    assert score_batch('100',2,0)['balance']==100
    with pytest.raises(TypeError):score_batch(100,2,0,redline=True)
    assert '暂不由看板计算' in describe_rules()['redline_notice']
    from app.assessment_rules import combined_fines
    with pytest.raises(ValueError):combined_fines({'shortage':0,'timeliness':0,'refund':0,'feedback':0,'redline':100000},0)
