from pathlib import Path
from copy import deepcopy
import json
import pytest
from app.inputs import fingerprint
from app.storage import ResultStore
from app.assessment_ledger import AssessmentLedger
from app.feedback import FeedbackStore
from app.feedback_binding import BindingStore
from app.manual_violations import ManualViolations
from app.monthly_shortage import VERSION as SHORTAGE_VERSION
from app.monthly_orders import VERSION as ORDER_VERSION

def fixture(tmp_path):
    from app.monthly_reports import MonthlyReports
    store=ResultStore(tmp_path/'results.sqlite3');feedback=FeedbackStore(store,tmp_path/'feedback');bindings=BindingStore(store,feedback,tmp_path/'bindings')
    manual=ManualViolations(store,tmp_path/'manual',today='2026-11-07');AssessmentLedger(store,manual)
    cohort=tmp_path/'cohort.json';cohort.write_text(json.dumps(dict(id='seven',snapshot_date='2026-11-07',cohort=[dict(supplier_no='XNS-1',supplier_name='甲',owner='月负责人')],aliases={'甲店':'XNS-1'},score_aliases={'甲':'XNS-1'}),ensure_ascii=False),encoding='utf-8')
    proof=fingerprint(cohort,'monthly_cohort')
    shortage=dict(month='2026-10',version=SHORTAGE_VERSION,complete=True,cohort=proof,daily_contributions=[{'source':'隔离样例'}],supplier_rows=[dict(supplier_no='XNS-1',p0=False,numerator=1,denominator=100,merchant_numerator=2,merchant_rate=.02,rate=.01)])
    orders=dict(month='2026-10',version=ORDER_VERSION,cohort=proof,metrics_complete=True,fine_basis_complete=True,complete=True,metric_statuses={k:dict(complete=True) for k in ('timeliness','procurement','refund')},
        supplier_rows=[dict(supplier_no='XNS-1',p0=False,timeliness=dict(numerator='99',denominator='100',rate=.99),procurement=dict(amount='10000'),refund=dict(numerator='20',denominator='1000',rate=.02),late_sku_count=1,merchant_refund_sku_count=1,untimely_net_amount='100')],source_batches={'payment':'sample','local':'sample','refund':'sample'})
    service=MonthlyReports(store,feedback,bindings,manual,tmp_path/'months',today='2026-11-07')
    return service,store,feedback,bindings,manual,cohort,shortage,orders

def test_partial_month_approval_preserves_missing_fines_and_never_posts_points(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    candidate=service.prepare('2026-10',cohort,shortage=shortage)
    row=candidate['data']['supplier_rows'][0]
    assert row['metrics']['shortage']['rate']==.02 and row['metrics']['timeliness']['rate'] is None
    assert row['fines']['shortage'] is None and row['fines']['total'] is None
    approved=service.approve(candidate['id'],'业务复核人','核准已齐指标，缺项继续等待')
    assert service.approve(candidate['id'],'业务复核人','重复请求')['id']==approved['id']
    report=service.reports('2026-10')[0]
    assert report['payload']['verified'] and not report['payload']['financial_complete'] and not report['payload']['complete']
    with store.connect() as c:assert c.execute('SELECT COUNT(*) FROM assessment_ledger').fetchone()[0]==0
    assert service.prepare('2026-10',cohort,shortage=shortage)['id']==candidate['id']
    from openpyxl import load_workbook
    wb=load_workbook(service.export('2026-10',tmp_path/'月表.xlsx'),read_only=True,data_only=False)
    assert list(wb['月度指标与罚款'].values)[1][2]==.02
    assert list(wb['月度指标与罚款'].values)[1][4] is None
    assert '来源与核准' in wb.sheetnames
    wb.close()

def test_candidate_combines_known_fines_but_missing_week_blocks_total(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    manual.review('2026-10','人工复核','资料完整')
    c=service.prepare('2026-10',cohort,shortage=shortage,orders=orders)
    r=c['data']['supplier_rows'][0]
    assert r['fines']['shortage']=='25.00' and r['fines']['timeliness']=='10.00' and r['fines']['refund']=='2.00'
    assert r['fines']['feedback'] is None and r['fines']['total'] is None and not r['financial_complete']
    assert r['month_feedback']['score'] is None and '2026-10-05' in r['missing_feedback_weeks']

def test_mismatched_cohort_cannot_mix_sources_or_approve_an_empty_candidate(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    broken=deepcopy(orders);broken['cohort']['sha256']='other'
    with pytest.raises(ValueError,match='名单'):service.prepare('2026-10',cohort,shortage=shortage,orders=broken)
    c=service.prepare('2026-10',cohort)
    with pytest.raises(ValueError):service.approve(c['id'],'复核','没有可核准指标')

def test_changed_source_requires_new_candidate_and_explicit_report_correction(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    c=service.prepare('2026-10',cohort,shortage=shortage,orders=orders);service.approve(c['id'],'复核','原核准')
    first=service.reports('2026-10')[0]
    revised=deepcopy(orders);revised['supplier_rows'][0]['refund']['numerator']='30';revised['supplier_rows'][0]['refund']['rate']=.03
    new=service.prepare('2026-10',cohort,shortage=shortage,orders=revised)
    assert c['id']!=new['id'];service.approve(new['id'],'复核','更正核准')
    reports=service.reports('2026-10');assert reports[0]['payload']['corrects']==first['id'] and len(reports)==2
    service.approve(c['id'],'复核','旧候选重试')
    assert service.reports('2026-10')[0]['id']==reports[0]['id']

def test_stale_draft_can_refresh_against_newly_approved_report_head(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    a=service.prepare('2026-10',cohort,shortage=shortage,orders=orders)
    changed=deepcopy(orders);changed['supplier_rows'][0]['refund'].update(numerator='30',rate=.03)
    stale=service.prepare('2026-10',cohort,shortage=shortage,orders=changed)
    service.approve(a['id'],'复核','先核准原版')
    with pytest.raises(ValueError,match='前版本'):service.approve(stale['id'],'复核','迟到提交')
    refreshed=service.prepare('2026-10',cohort,shortage=shortage,orders=changed)
    assert refreshed['id']!=stale['id']
    service.approve(refreshed['id'],'复核','重新核准修订')
    assert len(service.reports('2026-10'))==2

def test_future_observation_candidate_cannot_be_approved_before_seventh_day(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    candidate=service.prepare('2026-10',cohort,shortage=shortage,orders=orders)
    service.today='2026-11-02'
    with pytest.raises(ValueError,match='观察日'):service.approve(candidate['id'],'复核人','提前核准')
    assert service.reports('2026-10')==[]

def test_month_cannot_switch_frozen_cohort_after_any_report_was_approved(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    first=service.prepare('2026-10',cohort,shortage=shortage,orders=orders);service.approve(first['id'],'复核','原名单核准')
    snapshot=json.loads(cohort.read_text(encoding='utf-8'));snapshot['cohort'][0]['supplier_no']='XNS-2';snapshot['aliases']={'甲店':'XNS-2'};snapshot['score_aliases']={'甲':'XNS-2'};cohort.write_text(json.dumps(snapshot,ensure_ascii=False),encoding='utf-8')
    replacement=deepcopy(shortage);replacement['cohort']=fingerprint(cohort,'monthly_cohort');replacement['supplier_rows'][0]['supplier_no']='XNS-2'
    with pytest.raises(ValueError,match='名单'):service.prepare('2026-10',cohort,shortage=replacement)
    assert [r['payload']['supplier_no'] for r in service.summary('2026-10')['reports']]==['XNS-1']

def test_two_prepared_cohorts_cannot_both_be_approved_for_one_month(tmp_path):
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    first=service.prepare('2026-10',cohort,shortage=shortage)
    snapshot=json.loads(cohort.read_text(encoding='utf-8'));snapshot['cohort'][0]['supplier_no']='XNS-2';snapshot['aliases']={'甲店':'XNS-2'};snapshot['score_aliases']={'甲':'XNS-2'};cohort.write_text(json.dumps(snapshot,ensure_ascii=False),encoding='utf-8')
    replacement=deepcopy(shortage);replacement['cohort']=fingerprint(cohort,'monthly_cohort');replacement['supplier_rows'][0]['supplier_no']='XNS-2'
    second=service.prepare('2026-10',cohort,shortage=replacement)
    service.approve(first['id'],'复核','先核准第一名单')
    with pytest.raises(ValueError,match='名单'):service.approve(second['id'],'复核','迟到的第二名单')
    assert len(service.summary('2026-10')['reports'])==1

def test_legacy_internal_report_does_not_conflict_with_month_report_heads(tmp_path):
    from app.storage import encode
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    with store.connect() as c:c.execute('INSERT INTO assessment_reports VALUES (?,?,?,?,?)',('legacy','2026-10','approved',encode(dict(month='2026-10',supplier_no='XNS-1',complete=True)),'2026-11-07'))
    candidate=service.prepare('2026-10',cohort,shortage=shortage)
    assert candidate['data']['supplier_rows'][0]['corrects'] is None
    service.approve(candidate['id'],'复核','真实月候选核准')
    assert len(service.reports('2026-10'))==1
    with store.connect() as c:assert c.execute('SELECT COUNT(*) FROM assessment_reports').fetchone()[0]==2

def test_ambiguous_historical_score_code_is_not_claimed_by_current_name_fallback(tmp_path):
    from tests.test_feedback import content
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    snapshot=json.loads(cohort.read_text(encoding='utf-8'));snapshot['score_aliases']={};snapshot['score_alias_conflicts']={'甲':['XNS-1','XNS-2']};cohort.write_text(json.dumps(snapshot,ensure_ascii=False),encoding='utf-8')
    shortage['cohort']=fingerprint(cohort,'monthly_cohort');orders['cohort']=shortage['cohort']
    f.commit(f.preview(content(0,'甲','10.1-10.31'),'2026-10-01','2026-10-31','month','月分.xlsx')['preview_id'])
    candidate=service.prepare('2026-10',cohort,shortage=shortage,orders=orders)
    score=candidate['data']['supplier_rows'][0]['month_feedback']
    assert score['score'] is None and score['unknown_codes']==['甲']

def test_period_end_outside_scope_is_not_missing_score_and_complete_fines_can_confirm(tmp_path):
    from datetime import date,timedelta
    from tests.test_feedback import content
    from tests.test_feedback_binding import row
    from app.assessment_data import points_schedule
    from app.assessment_receivables import Receivables
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path);manual.review('2026-10','人工复核','资料完整')
    history=[row('XNS-1','甲',begin='2026-10-12'),row('XNS-2','乙')]
    for start in points_schedule('2026-10')['week_starts']:
        end=(date.fromisoformat(start)+timedelta(days=6)).isoformat()
        v=f.commit(f.preview(content(5,'乙',period=start+'-'+end),start,end,'period','评分.xlsx')['preview_id']);b.save(v['id'],history)
    candidate=service.prepare('2026-10',cohort,shortage=shortage,orders=orders);r=candidate['data']['supplier_rows'][0]
    assert r['fine_basis']['feedback_week_scope']==[False,True,True,True]
    assert r['fines']['feedback']=='0.00' and r['fines']['total']=='37.00' and r['financial_complete']
    service.approve(candidate['id'],'业务复核','全部罚项已核准，整月分尚未提供不代替')
    report=service.reports('2026-10')[0]
    due=Receivables(store,manual,today='2026-11-07').confirm(report['id'],'应缴确认人','统一确认依据')
    assert due['amount']=='37.00' and r['month_feedback']['score'] is None

def test_negative_purchase_is_preserved_but_cannot_become_complete_zero_fine(tmp_path):
    from datetime import date,timedelta
    from tests.test_feedback import content
    from tests.test_feedback_binding import row
    from app.assessment_data import points_schedule
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path);manual.review('2026-10','人工复核','资料完整')
    for start in points_schedule('2026-10')['week_starts']:
        end=(date.fromisoformat(start)+timedelta(days=6)).isoformat()
        v=f.commit(f.preview(content(5,'甲',period=start+'-'+end),start,end,'period','评分.xlsx')['preview_id']);b.save(v['id'],[row('XNS-1','甲')])
    shortage['supplier_rows'][0].update(merchant_numerator=0,denominator=0)
    o=orders['supplier_rows'][0];o.update(timeliness=dict(numerator=0,denominator=0),refund=dict(numerator=0,denominator=0),procurement=dict(amount='-1'),untimely_net_amount='0')
    c=service.prepare('2026-10',cohort,shortage=shortage,orders=orders);r=c['data']['supplier_rows'][0]
    assert r['metrics']['procurement']['amount']=='-1'
    assert not r['financial_complete'] and r['fines']['total'] is None

def test_month_report_api_only_approves_existing_candidate_and_exports_real_report(tmp_path):
    from fastapi.testclient import TestClient
    from app.server import create_app
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    candidate=service.prepare('2026-10',cohort,shortage=shortage,orders=orders)
    app=create_app(tmp_path);app.state.monthly_reports.today='2026-11-07'
    client=TestClient(app,base_url='http://localhost')
    assert client.get('/api/monthly-reports?month=2026-10').status_code==401
    client.headers['x-dashboard-token']=app.state.token
    assert client.get('/api/monthly-reports?month=2026-10').json()['candidates'][0]['approval_available']
    assert client.post('/api/monthly-reports/approve',json=dict(candidate_id=candidate['id'],reviewer='复核',evidence='依据',acknowledged=True,rate=0)).status_code==400
    response=client.post('/api/monthly-reports/approve',json=dict(candidate_id=candidate['id'],reviewer='复核',evidence='依据',acknowledged=True))
    assert response.status_code==200
    data=client.get('/api/monthly-reports?month=2026-10').json();assert len(data['reports'])==1 and data['total_fines'] is None
    assert client.get('/api/monthly-reports/export?month=2026-10&query=XNS-1').status_code==200
