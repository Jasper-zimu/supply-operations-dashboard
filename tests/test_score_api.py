from pathlib import Path
from datetime import date
from fastapi.testclient import TestClient
from app.server import create_app


def test_management_page_and_special_entry_are_local_and_protected(tmp_path):
    app=create_app(tmp_path,Path(__file__).parents[1]/'frontend')
    client=TestClient(app,base_url='http://localhost')
    page=client.get('/score-management')
    assert page.status_code==200 and '__API_TOKEN__' not in page.text
    assert 'dashboard-token' in page.text
    assert client.post('/api/score/adjustments',json={}).status_code==401
    app.state.score_adjustments.clock=lambda:date(2026,11,20)
    app.state.score_robot_path=tmp_path/'robot.sqlite'
    app.state.score_sync.enabled=True
    app.state.score_supplier_resolver=lambda no:dict(supplier_no=no,supplier_name='测试供应商',owner='甲',cooperation_status=2,deleted=0)
    headers={'X-Dashboard-Token':app.state.token}
    body=dict(supplier_no='001',kind='points',sign='-',amount='0.5',reason='额外履约扣分',request_id='test-request-00001')
    result=client.post('/api/score/adjustments',json=body,headers=headers)
    assert result.status_code==200,result.text
    again=client.post('/api/score/adjustments',json=body,headers=headers)
    assert result.json()['id']==again.json()['id']
    assert len(client.get('/api/score/adjustments',headers=headers).json())==1
    assert client.post('/api/score/adjustments',json=body,headers={**headers,'Origin':'https://evil.example'}).status_code==403
    assert not (tmp_path/'看板补充事件.json').exists()
    summary=client.get('/api/score/summary',headers=headers).json()
    assert summary['suppliers'][0]['current_score']==99.5


def test_special_fine_does_not_post_financial_receivable(tmp_path):
    app=create_app(tmp_path)
    app.state.score_adjustments.clock=lambda:date(2026,11,20)
    app.state.score_robot_path=tmp_path/'robot.sqlite'
    app.state.score_supplier_resolver=lambda no:dict(supplier_no=no,supplier_name='甲',owner='乙',cooperation_status=2,deleted=0)
    c=TestClient(app,base_url='http://localhost');h={'X-Dashboard-Token':app.state.token}
    result=c.post('/api/score/adjustments',headers=h,json=dict(supplier_no='001',kind='fine',sign='+',amount='123.45',reason='专项违约金',request_id='test-request-00002'))
    assert result.status_code==200
    with app.state.store.connect() as db:
        assert db.execute('select count(*) from special_score_events').fetchone()[0]==1
        assert db.execute('select count(*) from assessment_ledger').fetchone()[0]==0


def test_saved_adjustment_with_locked_sync_returns_saved_and_pending(tmp_path,monkeypatch):
    import sqlite3
    app=create_app(tmp_path);app.state.score_adjustments.clock=lambda:date(2026,11,19)
    app.state.score_supplier_resolver=lambda no:dict(supplier_no=no,supplier_name='甲',owner='乙',cooperation_status=2,deleted=0)
    def locked():raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(app.state.score_sync,'once',locked)
    c=TestClient(app,base_url='http://localhost')
    r=c.post('/api/score/adjustments',headers={'X-Dashboard-Token':app.state.token},json=dict(supplier_no='001',kind='points',sign='-',amount='1',reason='核查',request_id='locked-request-0001'))
    assert r.status_code==200 and r.json()['sync_status']=='待同步'
    assert len(app.state.score_adjustments.events())==1


def test_old_robot_sync_setting_cannot_enable_robot_writes(tmp_path,monkeypatch):
    import json
    import app.supplier_score as score
    folder=tmp_path/'supplier_score';folder.mkdir()
    (folder/'settings.json').write_text(json.dumps({'robot_sync_enabled':True}),encoding='utf-8')
    monkeypatch.setattr(score,'sync_external',lambda *a: (_ for _ in ()).throw(AssertionError('不得写机器人')))
    app=create_app(tmp_path)
    app.state.score_sync.once()
    assert not (tmp_path/'看板补充事件.json').exists()
    assert app.state.score_sync.status in ('本地来源待齐','本地事实已更新')


def test_feedback_upload_accepts_original_natural_weeks_and_known_inactive_supplier(tmp_path):
    import json
    from app.supplier_directory import SCHEMA
    from tests.test_feedback import content

    app = create_app(tmp_path)
    data_folder = tmp_path / 'supplier_score'
    data_folder.mkdir(exist_ok=True)
    directory = {
        'schema': SCHEMA,
        'queried_at': '2026-12-01T10:00:00+08:00',
        'suppliers': [{
            'supplier_no': '001', 'supplier_name': '历史供应商',
            'cooperation_status': 3, 'deleted': 0,
        }],
    }
    (data_folder / 'current_directory.json').write_text(json.dumps(directory), encoding='utf-8')
    client = TestClient(app, base_url='http://localhost')
    client.headers['X-Dashboard-Token'] = app.state.token
    for start, end, period in [('2026-11-09', '2026-11-15', '1109-1115'),
                               ('2026-11-16', '2026-11-22', '11.16-11.22')]:
        params = dict(start=start, end=end, filename='评分.xlsx')
        result = client.post('/api/score/feedback/preview', params=params,
                             content=content(code='历史供应商', period=period))
        assert result.status_code == 200, result.text
        assert result.json()['archived_score_count'] == 1
        saved = client.post('/api/score/feedback/commit', json={'preview_id': result.json()['preview_id']})
        assert saved.status_code == 200, saved.text
        assert [saved.json()['start'], saved.json()['end']] == [start, end]
        assert client.post('/api/score/feedback/preview', params=params,
                           content=content(code='查无此商', period=period)).status_code == 400
