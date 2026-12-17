import json
from datetime import date
import pytest
from app.storage import ResultStore
from app import supplier_score as score
from app.supplier_directory import SCHEMA


def setup(tmp_path,monkeypatch,batches=(),status='waiting'):
    store=ResultStore(tmp_path/'db.sqlite3')
    folder=tmp_path/'supplier_score';folder.mkdir(exist_ok=True)
    (folder/'current_directory.json').write_text(json.dumps(dict(schema=SCHEMA,queried_at='2026-11-19T09:00:00+08:00',suppliers=[dict(supplier_no=no,supplier_name='同名商',cooperation_status=2,deleted=0,active_point_count=1,responsible_person='甲') for no in ['S1','S2']])),encoding='utf-8')
    monkeypatch.setattr(score,'read_local_facts',lambda *a,**k:(list(batches),dict(status=status,path='C:/secret',sources={'shortage':{'status':'current','path':'C:/secret','source_result_id':'r1'}})),raising=False)
    monkeypatch.setattr(score,'read_robot',lambda *a:pytest.fail('不得读取机器人'))
    return store


def test_missing_sources_keep_all_current_members_at_100(tmp_path,monkeypatch):
    store=setup(tmp_path,monkeypatch)
    s=score.build_score_snapshot(store.path,today='2026-11-20')
    assert {r['supplier_no'] for r in s['suppliers']}=={'S1','S2'}
    assert all(r['current_score']==100 and not r['events'] for r in s['suppliers'])
    assert s['status']=='waiting'
    assert s['suppliers'][0]['daily'][0]['metrics']['late']['status']=='missing'
    assert 'secret' not in json.dumps(s)


def test_complete_empty_batches_emit_zero_and_preserve_number_identity(tmp_path,monkeypatch):
    day=date(2026,11,20)
    batches=[(m,day,[dict(supplier='S1',supplier_no='S1',skus=['a','a'],numerator=1,denominator=100,business_date='2026-11-19',source_result_id='r1')] if m=='shortage' else []) for m in score.METRICS]
    store=setup(tmp_path,monkeypatch,batches,'current')
    s=score.build_score_snapshot(store.path,today=day)
    a,b=sorted(s['suppliers'],key=lambda r:r['supplier_no'])
    assert a['current_score']==99.5 and b['current_score']==100
    assert len(a['events'])==len(b['events'])==2
    assert all(e['points_delta']==0 for e in b['events'])
    assert a['daily'][0]['metrics']['shortage']['source_result_ids']==['r1']
    assert a['events'][0].get('source_result_ids') is not None


def test_partial_day_does_not_fake_missing_metric(tmp_path,monkeypatch):
    store=setup(tmp_path,monkeypatch,[('shortage',date(2026,11,20),[])],'partial')
    s=score.build_score_snapshot(store.path,today='2026-11-20')
    assert s['status']=='partial'
    r=s['suppliers'][0]
    assert len(r['events'])==1
    assert r['daily'][0]['metrics']['late']['numerator'] is None


def test_reset_releases_month_cap_and_excludes_old_automatic_and_manual_points(tmp_path,monkeypatch):
    from app.score_adjustments import ScoreAdjustments
    batches=[('shortage',date(2026,11,d),[dict(supplier='S1',supplier_no='S1',skus=list(range(25)),numerator=25,denominator=100)]) for d in [19,20,21]]
    store=setup(tmp_path,monkeypatch,batches,'partial')
    supplier=dict(supplier_no='S1',supplier_name='旧名称',owner='甲')
    previous=ScoreAdjustments(store,today='2026-11-19')
    previous.record(dict(supplier_no='S1',kind='points',sign='-',amount='3',reason='重置前扣分',request_id='local-manual-00002'),supplier)
    previous.record(dict(supplier_no='S1',kind='fine',sign='+',amount='100',reason='既有罚款',request_id='local-manual-00003'),supplier)
    ScoreAdjustments(store,today='2026-11-20').record(dict(supplier_no='S1',kind='points',sign='-',amount='2',reason='核查',request_id='local-manual-00001'),dict(supplier_no='S1',supplier_name='旧名称',owner='甲'))
    s=score.build_score_snapshot(store.path,today='2026-11-21')
    a,b=sorted(s['suppliers'],key=lambda r:r['supplier_no'])
    assert s['start_date']=='2026-11-20'
    assert a['current_score']==83 and b['current_score']==100
    assert [(e['day'],e['points_delta']) for e in a['events']]==[('2026-11-20',-12.5),('2026-11-20',-2),('2026-11-21',-2.5)]
    assert a['events'][0]['opening']==100
    assert a['fines'][0]['amount']=='100.00'
    assert score.build_score_snapshot(store.path,today='2026-11-19')['status']=='not_started'


def test_zero_activity_keeps_batch_source_audit(tmp_path,monkeypatch):
    store=setup(tmp_path,monkeypatch,[('shortage',date(2026,11,20),[])],'partial')
    monkeypatch.setattr(score,'read_local_facts',lambda *a,**k:([('shortage',date(2026,11,20),[])],dict(status='partial',sources={'shortage':dict(status='current',business_date='2026-11-19',source_result_id='empty-r1')})))
    r=score.build_score_snapshot(store.path,today='2026-11-20')['suppliers'][0]
    assert r['daily'][0]['metrics']['shortage']['business_dates']==['2026-11-19']
    assert r['daily'][0]['metrics']['shortage']['source_result_ids']==['empty-r1']
    assert r['events'][0]['source_result_ids']==['empty-r1']


def test_local_source_failure_keeps_opening_and_error_status(tmp_path,monkeypatch):
    store=setup(tmp_path,monkeypatch)
    def fail(*a,**k):raise OSError('C:/secret/facts.sqlite3')
    monkeypatch.setattr(score,'read_local_facts',fail)
    s=score.build_score_snapshot(store.path,today='2026-11-20')
    assert s['status']=='error'
    assert [r['current_score'] for r in s['suppliers']]==[100,100]
    assert 'secret' not in json.dumps(s)


def test_local_sync_retries_saved_local_facts_without_shared_events(tmp_path,monkeypatch):
    from app import score_facts
    store=ResultStore(tmp_path/'db.sqlite3')
    real=score_facts.refresh_local_facts
    attempts=[]
    def transient(*args,**kwargs):
        attempts.append(1)
        if len(attempts)==1:raise OSError('占用')
        return real(*args,**kwargs)
    monkeypatch.setattr(score_facts,'refresh_local_facts',transient)
    sync=score.LocalScoreSync(store)
    with pytest.raises(OSError):sync.once()
    assert sync.status=='本地事实待重试'
    result=sync.once()
    assert result['status']=='waiting'
    assert (tmp_path/'supplier_score/facts.sqlite3').is_file()
    assert not (tmp_path/'看板补充事件.json').exists()

def test_weekly_feedback_gate_and_events_share_a_read_snapshot(tmp_path, monkeypatch):
    from app.feedback import FeedbackStore

    store = setup(tmp_path, monkeypatch)
    FeedbackStore(store, tmp_path/'feedback')
    original = score._feedback
    committed = False

    def feedback_then_commit(connection, *args, **kwargs):
        nonlocal committed
        result = original(connection, *args, **kwargs)
        if not committed:
            with store.connect() as writer:
                writer.execute('INSERT INTO feedback_versions VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    ('later', 'preview', 'period', '2026-11-16', '2026-11-22', 1, 'week.xlsx',
                     'hash', 'path', json.dumps({'scores':[{'code':'S1','score':'1'}],'examples':[]}), 'now'))
            committed = True
        return result

    monkeypatch.setattr(score, '_feedback', feedback_then_commit)
    first = score.build_score_snapshot(store.path, today='2026-11-22')
    assert first['feedback_periods'] == []
    second = score.build_score_snapshot(store.path, today='2026-11-22')
    assert second['feedback_periods'] == [dict(start='2026-11-16',end='2026-11-22',id='later')]

