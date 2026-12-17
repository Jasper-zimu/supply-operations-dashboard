from datetime import date
import json
import pytest
from tests.test_monthly_cohort import raw
from tests.test_monthly_order_batches import records


def test_review_uses_real_dates_and_cannot_be_presented_as_official(tmp_path):
    from app.monthly_order_batches import freeze_batch
    from app.monthly_orders import _validate_batch, _cohort
    from app.monthly_cohort import freeze_cohort
    old,new=records(tmp_path,observation='2026-11-03')
    batch=freeze_batch('2026-10','payment',old,new,tmp_path/'batches',observation='2026-11-03',today='2026-11-11',review=True)
    assert batch['review_only'] and batch['observation_date']=='2026-11-03'
    _validate_batch(batch,'2026-10','payment',date(2026,11,11))
    altered={**batch,'review_only':False}
    with pytest.raises(ValueError):_validate_batch(altered,'2026-10','payment',date(2026,11,11))
    p=tmp_path/'review.json'
    freeze_cohort('2026-10',raw('2026-11-11'),p,purpose='review',today='2026-11-11')
    snapshot,cohort,proof=_cohort(p,'2026-10',date(2026,11,11))
    assert snapshot['snapshot_date']=='2026-11-11' and 'XNS-1' in cohort
    changed=json.loads(p.read_text(encoding='utf-8'));changed['cohort'][0]['owner']='篡改'
    p.write_text(json.dumps(changed,ensure_ascii=False),encoding='utf-8')
    with pytest.raises(ValueError):_cohort(p,'2026-10',date(2026,11,11))


def test_review_not_mature_and_future_batches_are_rejected(tmp_path):
    from app.monthly_order_batches import freeze_batch
    old,new=records(tmp_path,observation='2026-11-02')
    with pytest.raises(ValueError):freeze_batch('2026-10','payment',old,new,tmp_path/'a',observation='2026-11-02',today='2026-11-11',review=True)
    old,new=records(tmp_path,observation='2026-11-12')
    with pytest.raises(ValueError):freeze_batch('2026-10','payment',old,new,tmp_path/'b',observation='2026-11-12',today='2026-11-11',review=True)


def test_review_reports_use_special_first_period_keep_raw_scores_and_cannot_approve(tmp_path):
    from tests.test_monthly_reports import fixture
    from tests.test_feedback import content
    from app.monthly_cohort import freeze_cohort
    from app.inputs import fingerprint
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    service.today='2026-11-11'
    freeze_cohort('2026-10',raw('2026-11-11'),tmp_path/'actual.json',purpose='review',today='2026-11-11')
    cohort=tmp_path/'actual.json'
    shortage['cohort']=orders['cohort']=fingerprint(cohort,'monthly_cohort')
    for start,end,score,code in [('2026-10-01','2026-10-11',0,'甲'),('2026-10-12','2026-10-18',5,'乙'),('2026-10-19','2026-10-25',5,'乙'),('2026-10-26','2026-11-01',5,'乙')]:
        f.commit(f.preview(content(score,code,period=start+'-'+end),start,end,'period','评分.xlsx')['preview_id'])
    candidate=service.prepare('2026-10',cohort,shortage=shortage,orders=orders)
    data=candidate['data'];row=data['supplier_rows'][0]
    assert data['review_only'] and not data['can_approve']
    assert row['fine_basis']['feedback_week_scores']==['0','5','5','5']
    assert row['fines']['feedback']=='2000.00'
    assert row['fines']['manual']=='0' and row['financial_complete']
    assert data['manual_review_evidence']['assumed_no_events']
    refs=row['fine_basis']['feedback_weeks']
    assert refs[0]['evidence_start']=='2026-10-01' and refs[0]['evidence_end']=='2026-10-11'
    assert refs[0]['binding_id'] is None and refs[0]['inline_evidence_id']
    assert not refs[0]['review_record']['defaulted'] and refs[1]['review_record']['defaulted']
    assert row['month_feedback']['score'] is None
    assert len(data['feedback_review_evidence'])==4
    with pytest.raises(ValueError):service.approve(candidate['id'],'业务复核','不能直接正式核准复核版')
    with store.connect() as c:
        assert c.execute('SELECT COUNT(*) FROM feedback_bindings').fetchone()[0]==0
        assert c.execute('SELECT COUNT(*) FROM assessment_month_approvals').fetchone()[0]==0


def test_review_shortage_reuses_certified_facts_without_changing_fact_engine(tmp_path):
    from app.monthly_review_shortage import summarize_month
    from app.monthly_cohort import freeze_cohort
    from app.monthly_shortage import prepare_day
    from tests.test_monthly_shortage import inputs
    from app.inputs import fingerprint
    engine=fingerprint('app/monthly_shortage.py','engine')
    facts=[]
    for day in range(1,32):
        business=f'2026-10-{day:02}'
        a=inputs(tmp_path/f'i{day}',business,plan=[['1','店甲','1688','店1','库存不足']],supply=[['1','店甲','p','s','1688','店1']])
        p=tmp_path/f'f{day}.sqlite3';prepare_day(a,p,p0_skus=['1']);facts.append(p)
    p=tmp_path/'review.json';freeze_cohort('2026-10',raw('2026-11-11'),p,purpose='review',today='2026-11-11')
    result=summarize_month('2026-10',facts,p,today='2026-11-11')
    assert result['complete'] and result['review_only']
    row=next(r for r in result['supplier_rows'] if not r['p0'])
    assert row['denominator']==row['merchant_numerator']==31
    assert fingerprint('app/monthly_shortage.py','engine')['sha256']==engine['sha256']
    facts[0].write_bytes(b'bad')
    with pytest.raises(Exception):summarize_month('2026-10',facts,p,today='2026-11-11')
