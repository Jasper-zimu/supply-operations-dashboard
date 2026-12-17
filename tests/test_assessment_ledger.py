import sqlite3
import pytest
from app.storage import ResultStore,encode
from app.assessment_ledger import AssessmentLedger

@pytest.fixture(autouse=True)
def settlement_clock(monkeypatch):
    from datetime import datetime,timezone
    monkeypatch.setattr('app.assessment_ledger.shanghai_clock',lambda:datetime(2027,4,1,tzinfo=timezone.utc),raising=False)

def approved(store,identity,month,shortage=0,weeks=(),redline=None,redline_clear=True):
    from app.manual_violations import ManualViolations
    from app.assessment_rules import VERSION
    m=ManualViolations(store,store.path.parent/'manual_violations',today='2027-02-01')
    review=m.review(month,'复核人','隔离测试已核对人工及红线',redline_clear=redline_clear)
    from datetime import date,timedelta
    a=date.fromisoformat(month+'-01');starts=[]
    while a.strftime('%Y-%m')==month:
        if a.weekday()==0:starts.append(a.isoformat())
        a+=timedelta(days=1)
    complete_weeks=list(weeks)+[dict(shortage=0,timeliness=0,refund=0,feedback=0) for _ in range(len(starts)-len(weeks))]
    payload={'supplier_no':'XNS-1','month':month,'counts':{'shortage':shortage,'timeliness':0,'refund':0},'weeks':complete_weeks,'week_starts':starts,'complete':True,'verified':True,'rule_version':VERSION,'manual_review_id':review['id']}
    if redline is not None:payload['redline']=redline
    with store.connect() as c:c.execute('INSERT INTO assessment_reports VALUES (?,?,?,?,?)',(identity,month,'approved',encode(payload),'2026-10-30'))

def test_only_published_verified_report_can_post_and_batch_is_idempotent(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s)
    with pytest.raises(ValueError):l.post_report('missing')
    assert l.summary('XNS-1')['balance'] is None
    approved(s,'oct','2026-10',shortage=10)
    from decimal import Decimal
    r=l.post_report('oct');assert Decimal(r['opening'])==100 and Decimal(r['closing'])==95
    assert l.post_report('oct')['id']==r['id'] and len(l.entries())==1
    with pytest.raises(sqlite3.IntegrityError):
        with s.connect() as c:c.execute("UPDATE assessment_ledger SET closing='100'")

def test_backdated_and_incomplete_report_cannot_rewrite_ledger(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s)
    approved(s,'nov','2026-11');l.post_report('nov')
    approved(s,'oct','2026-10')
    with pytest.raises(ValueError):l.post_report('oct')
    with s.connect() as c:c.execute('INSERT INTO assessment_reports VALUES (?,?,?,?,?)',('bad','2026-12','draft',encode({'complete':False}),'2026-10-30'))
    with pytest.raises(ValueError):l.post_report('bad')
    assert len(l.entries())==1


def test_excess_reward_not_carried_and_new_year_restarts_at_100(tmp_path):
    from decimal import Decimal
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s)
    approved(s,'oct','2026-10',weeks=[dict(shortage=2,timeliness=0,refund=0,feedback=0)])
    first=l.post_report('oct');assert Decimal(first['closing'])==100
    approved(s,'nov','2026-11',shortage=10)
    assert Decimal(l.post_report('nov')['closing'])==95
    approved(s,'jan','2027-01')
    assert Decimal(l.post_report('jan')['opening'])==100

def test_manual_deductions_join_same_batch_and_missing_review_rejected(tmp_path):
    from app.manual_violations import ManualViolations
    from tests.test_manual_violations import body,save,SUP
    from decimal import Decimal
    s=ResultStore(tmp_path/'db.sqlite3');m=ManualViolations(s,tmp_path/'manual',today='2027-02-01');l=AssessmentLedger(s,m)
    for key in ('a','b','c'):save(m,body(key))
    approved(s,'oct','2026-10',shortage=10)
    # 同一数据库核对快照已包含三次事件：10+10+20，加SKU扣5，共扣45。
    entry=l.post_report('oct');assert Decimal(entry['closing'])==55 and entry['payload']['manual']['fine']==3000
    assert len(l.entries())==1

def test_redline_reports_cannot_change_board_balance(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s)
    approved(s,'oct','2026-10',weeks=[dict(shortage=2,timeliness=0,refund=0,feedback=0)],redline=dict(status='confirmed',confirmed_month='2026-10',case_no='核定红线1',confirmed_by='核定人',evidence_ref='已审批依据'))
    with pytest.raises(ValueError):l.post_report('oct')
    approved(s,'nov','2026-11',redline=True)
    with pytest.raises(ValueError):l.post_report('nov')
    assert l.entries()==[]

def test_seventh_day_report_cannot_post_points_before_full_week_maturity(tmp_path,monkeypatch):
    from datetime import datetime,timezone
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s);approved(s,'oct','2026-10')
    monkeypatch.setattr('app.assessment_ledger.shanghai_clock',lambda:datetime(2026,11,7,tzinfo=timezone.utc),raising=False)
    with pytest.raises(ValueError,match='成熟'):l.post_report('oct')
    assert l.entries()==[]

def test_month_report_cannot_omit_owned_week_even_when_marked_verified(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s)
    from app.assessment_rules import VERSION
    payload={'month':'2026-10','supplier_no':'XNS-1','complete':True,'verified':True,'rule_version':VERSION,'counts':dict(shortage=0,timeliness=0,refund=0),'weeks':[],'week_starts':[]}
    with s.connect() as c:c.execute('INSERT INTO assessment_reports VALUES (?,?,?,?,?)',('bad-weeks','2026-10','approved',encode(payload),'2026-12-02'))
    with pytest.raises(ValueError,match='周'):l.post_report('bad-weeks')


def test_future_month_requires_this_month_redline_clear_before_zero_posting(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s)
    approved(s,'nov','2026-11',redline_clear=False)
    with pytest.raises(ValueError,match='红线'):l.post_report('nov')
    assert l.entries()==[]


def test_old_approved_report_cannot_post_after_monthly_confirmation_is_withdrawn(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');l=AssessmentLedger(s)
    l.manual.clock=lambda:__import__('datetime').date(2027,2,1)
    approved(s,'nov','2026-11',redline_clear=True)
    l.manual.review('2026-11','新复核人','撤回无红线确认，待重新核对',redline_clear=False)
    with pytest.raises(ValueError,match='核对版本|红线'):l.post_report('nov')
    assert l.entries()==[]
