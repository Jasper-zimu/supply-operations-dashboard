import json
import sqlite3
from datetime import date
from pathlib import Path
from app.storage import ResultStore
from app.supplier_score import build_score_snapshot, sync_external, fine_for_rate
from app.score_adjustments import ScoreAdjustments


def robot(path):
    with sqlite3.connect(path) as c:
        c.executescript('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT); CREATE TABLE batches(metric TEXT,day TEXT,body TEXT,PRIMARY KEY(metric,day));')
        c.execute('insert into meta values (?,?)',('start','2026-11-19'))
        for i in range(19,23):
            for m in ('shortage','late','refund'):
                r=dict(supplier='甲',skus=['1'] if m=='shortage' else [],numerator=1 if m=='shortage' else 100 if m=='late' else 0,denominator=100,details=[],business_date='2026-11-18',late_net_paid='0.00',late_amount_status='完整')
                c.execute('insert into batches values (?,?,?)',(m,f'2026-11-{i}',json.dumps([r])))


def test_before_start_hides_all_scores_and_does_not_create_source(tmp_path):
    store=ResultStore(tmp_path/'db.sqlite3')
    missing=tmp_path/'missing.sqlite'
    s=build_score_snapshot(store.path,today='2026-11-18',robot_path=missing)
    assert s['status']=='not_started' and not s['suppliers']
    assert not missing.exists()


def test_daily_weekly_monthly_share_one_local_score_and_never_touch_robot(tmp_path,monkeypatch):
    store=ResultStore(tmp_path/'db.sqlite3');source=tmp_path/'robot.sqlite';robot(source)
    before=source.read_bytes()
    from app.supplier_score import read_robot
    batches,_=read_robot(source)
    monkeypatch.setattr('app.supplier_score.read_local_facts',lambda *a,**k: ([(m,d,[dict(r,supplier='S1',supplier_no='S1',supplier_name='甲') for r in rows]) for m,d,rows in batches],{'status':'waiting'}))
    s=build_score_snapshot(store.path,today='2026-11-23',robot_path=source,fine_mode='monthly_max')
    r=next(r for r in s['suppliers'] if r['supplier']=='甲')
    assert r['current_score']==100  # 基础扣1.5分，周揽收/退款奖励共4分，封顶100。
    assert len([e for e in r['events'] if e['kind']=='weekly'])==1
    assert r['daily'][0]['date']=='2026-11-20'
    assert r['daily'][0]['shortage_rate']==.01
    assert source.read_bytes()==before


def test_fine_thresholds_and_missing_basis_never_zero():
    assert fine_for_rate('refund',.005,'1000')=='0.00'
    assert fine_for_rate('refund',.006,'1000')=='100.00'
    assert fine_for_rate('late',.995,None)=='0.00'
    assert fine_for_rate('late',.97,None) is None
    assert fine_for_rate('shortage',.03,'100000')=='250.00'
    assert fine_for_rate('shortage',.05,'100000')=='500.00'


def test_sync_special_void_filters_original_instead_of_double_subtraction(tmp_path):
    store=ResultStore(tmp_path/'db.sqlite3');source=tmp_path/'robot.sqlite';robot(source)
    adj=ScoreAdjustments(store,today='2026-11-19')
    a=adj.record(dict(supplier_no='001',kind='points',sign='+',amount='10',reason='专项奖励',request_id='request-0000000001'),dict(supplier_no='001',supplier_name='甲',owner='张'))
    adj.void(a['id'],'撤销录错','request-0000000002')
    result=sync_external(store,source)
    assert result['manual']==[]
    assert json.loads(source.with_name('看板补充事件.json').read_text(encoding='utf-8'))['manual']==[]


def test_local_number_ownership_and_invalid_business_path_not_published(tmp_path,monkeypatch):
    store=ResultStore(tmp_path/'db.sqlite3');source=tmp_path/'robot.sqlite';robot(source)
    mapping=dict(suppliers={'甲店':dict(supplier_no='S1',code='甲',supplier='甲店',owner='张',identity='partner')})
    mid=store.save_mapping(mapping)
    store.save_result('shortage','2026-11-18',{},mid,'v',{})
    with sqlite3.connect(source) as c:
        raw=c.execute("select body from batches where metric='shortage' and day='2026-11-19'").fetchone()[0]
        rows=json.loads(raw);rows[0]['supplier']='甲店';rows[0]['business_date']='C:/secret/file.xlsx'
        c.execute("update batches set body=? where metric='shortage' and day='2026-11-19'",(json.dumps(rows),))
        c.execute('insert into batches values (?,?,?)',('weekly','2026-11-16',json.dumps([dict(supplier='甲店',kind='feedback',feedback_score=0,details=[dict(path='C:/secret/file.xlsx')])])))
    monkeypatch.setattr('app.supplier_score.read_local_facts',lambda *a,**k: ([('shortage',date(2026,11,20),[dict(supplier='S1',supplier_no='S1',skus=['1'],numerator=1,denominator=100,business_date='C:/secret/file.xlsx')])],{'status':'partial'}))
    s=build_score_snapshot(store.path,today='2026-11-23',robot_path=source)
    assert len(s['suppliers'])==1 and s['suppliers'][0]['supplier_no']=='S1'
    assert s['suppliers'][0]['daily'][0]['shortage_rate']==.01
    assert 'secret' not in json.dumps(s)
    p=sync_external(store,source)
    assert p['supplier_aliases']['甲店']=='甲'


def test_sync_retry_rebuilds_saved_events_after_transient_failure(tmp_path,monkeypatch):
    import app.supplier_score as module
    store=ResultStore(tmp_path/'db.sqlite3');sync=module.ScoreSync(store,lambda:tmp_path/'robot.sqlite')
    real=module.sync_external;calls=[]
    def fail_once(*args):
        calls.append(1)
        if len(calls)==1:raise OSError('占用')
        return real(*args)
    monkeypatch.setattr(module,'sync_external',fail_once)
    import pytest
    with pytest.raises(OSError):sync.once()
    assert sync.status=='待同步'
    sync.once()
    assert sync.status=='已同步机器人' and (tmp_path/'看板补充事件.json').is_file()


def test_same_name_different_numbers_never_merge_scores(tmp_path):
    store=ResultStore(tmp_path/'db.sqlite3');source=tmp_path/'robot.sqlite';robot(source)
    mid=store.save_mapping(dict(suppliers={n:dict(supplier_no=n,code='甲',supplier=n,identity='partner') for n in ('S1','S2')}))
    store.save_result('shortage','2026-11-18',{},mid,'v',{})
    s=build_score_snapshot(store.path,today='2026-11-23',robot_path=source)
    assert {r['supplier_no'] for r in s['suppliers']}=={'S1','S2'}
    assert all(r['current_score']==100 for r in s['suppliers'])
    aliases=sync_external(store,source)['supplier_aliases']
    assert '甲' not in aliases and aliases['S1']!=aliases['S2']


def test_feedback_survives_supplier_removed_from_latest_catalogue(tmp_path,monkeypatch):
    from app.feedback import FeedbackStore
    from tests.test_feedback import content
    from datetime import datetime
    monkeypatch.setattr('app.feedback.shanghai_clock',lambda:datetime(2026,11,24))
    store=ResultStore(tmp_path/'db.sqlite3')
    def save(day,members):
        mid=store.save_mapping(dict(suppliers={no:dict(supplier_no=no,code=name,supplier=no,identity='partner') for no,name in members}))
        store.save_result('shortage',day,{},mid,'v',{})
    save('2026-11-18',[('S1','甲'),('S2','乙')])
    feedback=FeedbackStore(store,tmp_path/'feedback')
    preview=feedback.preview(content(score=0,code='甲',period='11.19-11.22'),'2026-11-19','2026-11-22','period','评分.xlsx')
    feedback.commit(preview['preview_id'])
    save('2026-11-23',[('S2','乙')])
    payload=sync_external(store,tmp_path/'robot.sqlite')
    assert len(payload['feedback'])==1 and payload['feedback'][0]['supplier_no']=='S1'
    snapshot=build_score_snapshot(store.path,today='2026-11-24',robot_path=tmp_path/'missing.sqlite')
    member=next(r for r in snapshot['suppliers'] if r['supplier_no']=='S1')
    assert member['feedback'][0]['score']=='0'
    assert member['current_score']==95
