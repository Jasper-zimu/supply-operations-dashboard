from app.storage import ResultStore
from app.feedback import FeedbackStore
from app.assessment_data import month_status

def test_seventh_day_policy_distinguishes_not_due_from_missing_source(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');f=FeedbackStore(s,tmp_path/'feedback')
    m=month_status(s,f,'2026-10',today='2026-10-30')
    assert m['due_date']=='2026-11-07' and m['cutoff'] is None
    assert m['comparison_due_date']=='2026-11-10' and m['schedule_status']=='暂定'
    assert m['snapshot_mode']=='first_validated_complete_batch_on_publication_day'
    assert m['comparison']['status']=='待真实双时点来源'
    assert all(m['metrics'][k]['status']=='待到期' for k in ('shortage','timeliness','procurement'))
    assert month_status(s,f,'2026-09',today='2026-10-30')['metrics']['procurement']['status']=='待来源'
    assert m['metrics']['refund']['status']=='待独立月观察日'
    assert m['metrics']['refund']['source_due_date']=='2026-11-03'
    assert month_status(s,f,'2026-10',today='2026-11-03')['metrics']['refund']['status']=='待独立月观察来源及七日名单'
    assert m['feedback']['status']=='待导入' and m['can_publish'] is False

def test_daily_results_never_replace_independent_month_source(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');f=FeedbackStore(s,tmp_path/'feedback');m=s.save_mapping({})
    s.save_result('procurement','2026-09-01',{'metrics':[]},m,'v',{})
    r=month_status(s,f,'2026-09',today='2026-10-30')
    assert r['metrics']['procurement']['saved_daily_count']==1
    assert r['metrics']['procurement']['status']=='待来源' and not r['can_publish']


def test_october_points_wait_until_last_owned_payment_week_matures(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');f=FeedbackStore(s,tmp_path/'feedback')
    r=month_status(s,f,'2026-10',today='2026-11-07')
    assert r['points']['earliest_settlement_date']=='2026-12-01'
    assert r['points']['week_starts']==['2026-10-05','2026-10-12','2026-10-19','2026-10-26']
    assert r['points']['status']=='待全部周成熟' and not r['points']['can_settle']
    assert month_status(s,f,'2026-10',today='2026-12-01')['points']['status']=='待完整依据与核准'
