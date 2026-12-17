import json
from datetime import date
from decimal import Decimal
import pytest
from app.storage import ResultStore,encode
from app.assessment_rules import VERSION

def revised_report(store,previous,identity,amount,corrects):
    from copy import deepcopy
    p=deepcopy(previous);p['fine_basis']['merchant_refund']=str(Decimal(amount)*10);p['corrects']=corrects
    with store.connect() as c:c.execute('INSERT INTO assessment_reports VALUES (?,?,?,?,?)',(identity,'2026-10','approved',encode(p),'2026-11-07'))
    return p

def test_report_correction_appends_delta_and_preserves_receipts_and_reconciliations(tmp_path):
    r,s,p=setup(tmp_path);p['fine_basis']['merchant_refund']='10000'
    with s.connect() as c:c.execute('UPDATE assessment_reports SET payload=?',(encode(p),))
    due=r.confirm('report-1','确认人','原核准依据');payment=r.receive(due['id'],'流水1','2026-11-07','800','出纳','回单')
    r.reconcile(payment['id'],'2026-11-07','核销人','原核销依据')
    second=revised_report(s,p,'report-2','600','report-1')
    preview=r.preview_adjustment(due['id'],'report-2')
    assert preview['previous_amount']=='1000.00' and preview['delta']=='-400.00' and preview['amount']=='600.00'
    adjustment=r.adjust(due['id'],'report-2','report-1','复核人','更正核准依据','原退款补齐')
    assert r.adjust(due['id'],'report-2','report-1','复核人','重试','重试')['id']==adjustment['id']
    summary=r.summary(due['id'])
    assert summary['receivable']==due and summary['current_amount']=='600.00' and summary['adjustment_amount']=='-400.00'
    assert summary['paid']=='800.00' and summary['overpaid']=='200.00' and summary['unpaid']=='0.00'
    assert summary['reconciled']=='800.00' and len(summary['payments'])==1 and summary['status']=='多缴待人工处理'
    third=revised_report(s,second,'report-3','900','report-2')
    r.adjust(due['id'],'report-3','report-2','复核人','再核准依据','追加核准项目')
    summary=r.summary(due['id']);assert summary['current_amount']=='900.00' and summary['unpaid']=='100.00' and summary['overpaid']=='0.00'
    assert len(summary['adjustments'])==2 and summary['receivable']['amount']=='1000.00'
    from openpyxl import load_workbook
    wb=load_workbook(r.export('2026-10',tmp_path/'差额.xlsx'),read_only=True,data_only=False)
    assert '应缴调整历史' in wb.sheetnames
    assert list(wb['应缴汇总'].values)[1][3:6]==('900.00','800.00','100.00')
    wb.close()

def test_adjustment_does_not_allow_extra_collection_or_reconciliation_of_overpaid_amount(tmp_path):
    r,s,p=setup(tmp_path);a=r.confirm('report-1','确认人','依据')
    pay=r.receive(a['id'],'流水1','2026-11-07','.80','出纳','回单')
    revised_report(s,p,'report-2','.60','report-1');r.adjust(a['id'],'report-2','report-1','复核人','更正依据','补齐依据')
    with pytest.raises(ValueError,match='应缴'):r.receive(a['id'],'流水2','2026-11-07','.01','出纳','回单')
    with pytest.raises(ValueError,match='核销'):r.reconcile(pay['id'],'2026-11-07','核销人','依据')
    assert r.summary(a['id'])['overpaid']=='0.20'

def test_stale_or_unlinked_report_cannot_revert_current_receivable(tmp_path):
    r,s,p=setup(tmp_path);a=r.confirm('report-1','确认人','依据')
    revised_report(s,p,'report-2','.60','report-1');revised_report(s,p,'report-3','.70','report-1')
    r.preview_adjustment(a['id'],'report-2')
    r.adjust(a['id'],'report-3','report-1','复核人','依据','更正')
    with pytest.raises(ValueError,match='版本'):r.adjust(a['id'],'report-2','report-1','复核人','依据','迟到提交')
    revised_report(s,p,'unlinked','.1',None)
    with pytest.raises(ValueError):r.preview_adjustment(a['id'],'unlinked')
    assert r.summary(a['id'])['current_amount']=='0.70'

def setup(tmp_path,*,store=None,**changes):
    from app.assessment_receivables import Receivables
    from app.manual_violations import ManualViolations
    from app.assessment_data import points_schedule
    store=store or ResultStore(tmp_path/'db.sqlite3');manual=ManualViolations(store,tmp_path/'manual',today='2026-11-07')
    review=manual.review('2026-10','复核员','十月人工资料已完整核对')
    # 正式报告由可信月计算/核准链路生成；网页没有任意报告写入口。
    proof={k:dict(complete=True,mature=True,numerator=0,denominator=0) for k in ('shortage','timeliness')}
    payload=dict(month='2026-10',supplier_no='XNS-1',supplier_name='主体甲',verified=True,financial_complete=True,rule_version=VERSION,
        manual_review_id=review['id'],source_versions=['独立月来源签名'],fine_basis=dict(shortage_rate=None,monthly_net='0',timely_rate=None,untimely_net='0',merchant_refund='10',feedback_week_scores=[5,5,5,5],
        rate_evidence=proof,refund_complete=True,feedback_complete=True,feedback_week_starts=points_schedule('2026-10')['week_starts']))
    payload.update(changes)
    with store.connect() as c:
        c.execute('CREATE TABLE IF NOT EXISTS assessment_reports(id TEXT PRIMARY KEY,month TEXT,status TEXT,payload TEXT,created_at TEXT)')
        c.execute('INSERT INTO assessment_reports VALUES (?,?,?,?,?)',('report-1','2026-10','approved',encode(payload),'2026-11-07'))
    return Receivables(store,manual,today='2026-11-07'),store,payload

def test_all_fines_required_but_points_maturity_does_not_block_financial_confirmation(tmp_path):
    r,s,p=setup(tmp_path)
    preview=r.preview('report-1')
    assert preview['amount']=='1.00' and r.list('2026-10')==[]
    a=r.confirm('report-1','核定员','已核准十月全部罚项')
    assert Decimal(a['amount'])==1
    assert r.confirm('report-1','核定员','重复确认')['id']==a['id']
    assert len(r.list('2026-10'))==1 and r.summary(a['id'])['unpaid']=='1.00'
    assert a['payload']['core']['shortage']=='0.00'
    with pytest.raises(Exception):
        with s.connect() as c:c.execute('DELETE FROM assessment_receivables')

@pytest.mark.parametrize('change',[{'financial_complete':False},{'verified':False},{'rule_version':'old'},{'fine_basis':{}},{'manual_review_id':'missing'}])
def test_missing_or_unverified_fines_never_become_receivable(tmp_path,change):
    r,s,p=setup(tmp_path,**change)
    with pytest.raises(ValueError):r.confirm('report-1','核定员','依据')
    assert r.list('2026-10')==[]

def test_missing_week_or_zero_denominator_anomaly_remains_pending(tmp_path):
    r,s,p=setup(tmp_path);p['fine_basis']['feedback_week_scores']=[5,5,5]
    with s.connect() as c:c.execute('UPDATE assessment_reports SET payload=?',(encode(p),))
    with pytest.raises(ValueError,match='周'):r.confirm('report-1','核定员','依据')

@pytest.mark.parametrize('proof',[None,{},dict(complete=False,mature=True,numerator=1,denominator=50),dict(complete=True,mature=False,numerator=1,denominator=50),dict(complete=True,mature=True,numerator=None,denominator=50)])
def test_financial_confirmation_cannot_fall_back_to_bare_rate_without_complete_evidence(tmp_path,proof):
    r,s,p=setup(tmp_path);b=p['fine_basis'];b.update(shortage_rate='.02',monthly_net='100',timely_rate='.99',untimely_net='100',rate_evidence={'shortage':proof,'timeliness':proof})
    with s.connect() as c:c.execute('UPDATE assessment_reports SET payload=?',(encode(p),))
    with pytest.raises(ValueError,match='业务依据'):r.preview('report-1')
    with pytest.raises(ValueError):r.confirm('report-1','核定员','依据')
    assert r.list('2026-10')==[]

def test_concurrent_receipts_cannot_exceed_confirmed_amount(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    r,s,p=setup(tmp_path);a=r.confirm('report-1','核定员','依据')
    def receive(i):
        try:return r.receive(a['id'],'并发流水'+str(i),'2026-11-07','.75','出纳','回单')
        except ValueError:return None
    with ThreadPoolExecutor(max_workers=2) as pool:answers=list(pool.map(receive,range(2)))
    assert sum(v is not None for v in answers)==1 and r.summary(a['id'])['paid']=='0.75'

def test_receipts_partial_duplicate_overpay_and_reconciliation(tmp_path):
    r,s,p=setup(tmp_path);a=r.confirm('report-1','核定员','依据')
    body=dict(receivable_id=a['id'],receipt_no='银行流水1',paid_date='2026-11-07',amount='.40',registered_by='出纳',evidence='回单1')
    one=r.receive(**body);assert r.receive(**body)['id']==one['id']
    summary=r.summary(a['id']);assert summary['paid']=='0.40' and summary['unpaid']=='0.60' and summary['reconciled']=='0.00'
    with pytest.raises(ValueError):r.receive(**{**body,'amount':'.5'})
    with pytest.raises(ValueError):r.receive(**{**body,'receipt_no':'银行流水2','amount':'.61'})
    with pytest.raises(ValueError):r.receive(**{**body,'receipt_no':'银行流水2','amount':'.001'})
    with pytest.raises(ValueError):r.receive(**{**body,'receipt_no':'银行流水2','paid_date':'2026-11-08'})
    r.reconcile(one['id'],'2026-11-07','核销员','月账核销依据')
    r.reconcile(one['id'],'2026-11-07','核销员','月账核销依据')
    assert r.summary(a['id'])['reconciled']=='0.40'
    r.receive(**{**body,'receipt_no':'银行流水2','amount':'.60'})
    assert r.summary(a['id'])['status']=='已缴清待核销'
    from openpyxl import load_workbook
    path=r.export('2026-10',tmp_path/'导出.xlsx',supplier_no='XNS-1')
    wb=load_workbook(path,read_only=True,data_only=False)
    assert {'应缴汇总','缴纳流水','核销明细','核定依据'}<=set(wb.sheetnames)
    assert list(wb['缴纳流水'].values)[1][2]=='银行流水1'
    wb.close()

def test_financial_api_requires_token_and_never_accepts_arbitrary_amount(tmp_path):
    from fastapi.testclient import TestClient
    from app.server import create_app
    app=create_app(tmp_path);client=TestClient(app,base_url='http://localhost')
    assert client.get('/api/assessment-receivables?month=2026-10').status_code==401
    client.headers['x-dashboard-token']=app.state.token
    assert client.get('/api/assessment-receivables?month=2026-10').json()['records']==[]
    assert client.post('/api/assessment-receivables/confirm',json={'report_id':'made-up','amount':'0','reviewer':'我','evidence':'随手填','acknowledged':True}).status_code==400
    assert client.post('/api/assessment-receivables/confirm',json={'report_id':'made-up','reviewer':'我','evidence':'随手填','acknowledged':True}).status_code==400
    assert client.post('/api/assessment-receivables/adjust',json={'receivable_id':'x','report_id':'x','previous_report_id':'x','reviewer':'我','evidence':'依据','reason':'更正','delta':'-100','acknowledged':True}).status_code==400

def test_competing_adjustment_reports_cannot_both_change_same_previous_version(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    r,s,p=setup(tmp_path);a=r.confirm('report-1','确认人','依据')
    for identity,value in [('r2','.6'),('r3','.7')]:revised_report(s,p,identity,value,'report-1')
    def apply(identity):
        try:return r.adjust(a['id'],identity,'report-1','确认人','依据','更正')
        except ValueError:return None
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(apply,['r2','r3']))
    assert sum(v is not None for v in results)==1 and len(r.summary(a['id'])['adjustments'])==1

def test_adjustment_api_previews_only_unapplied_revision_and_derives_delta(tmp_path):
    from fastapi.testclient import TestClient
    from app.server import create_app
    app=create_app(tmp_path/'web');r,s,p=setup(tmp_path,store=app.state.store)
    a=r.confirm('report-1','确认人','依据');revised_report(s,p,'r2','.6','report-1')
    client=TestClient(app,base_url='http://localhost',headers={'x-dashboard-token':app.state.token})
    body=dict(receivable_id=a['id'],report_id='r2',previous_report_id='report-1',reviewer='复核人',evidence='核准依据',reason='更正',acknowledged=True)
    data=client.get('/api/assessment-receivables?month=2026-10&supplier_no=XNS-1').json()
    assert len(data['previews'])==1 and data['previews'][0]['kind']=='adjustment' and data['previews'][0]['delta']=='-0.40'
    response=client.post('/api/assessment-receivables/adjust',json=body)
    assert response.status_code==200 and response.json()['delta']=='-0.40'
    assert client.post('/api/assessment-receivables/adjust',json=body).json()['id']==response.json()['id']
    data=client.get('/api/assessment-receivables?month=2026-10').json()
    assert data['previews']==[] and len(data['records'])==1 and data['records'][0]['current_amount']=='0.60'

@pytest.mark.parametrize('change',[{'supplier_no':'XNS-other'},{'month':'2026-11'},{'financial_complete':False}])
def test_adjustment_rejects_wrong_subject_month_or_incomplete_revision(tmp_path,change):
    r,s,p=setup(tmp_path);a=r.confirm('report-1','确认人','依据')
    revised=revised_report(s,p,'r2','.6','report-1');revised.update(change)
    with s.connect() as c:c.execute('UPDATE assessment_reports SET payload=? WHERE id=?',(encode(revised),'r2'))
    with pytest.raises(ValueError):r.adjust(a['id'],'r2','report-1','确认人','依据','更正')
    assert r.summary(a['id'])['current_amount']=='1.00' and r.summary(a['id'])['adjustments']==[]
