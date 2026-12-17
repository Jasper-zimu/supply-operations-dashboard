from fastapi.testclient import TestClient
from tests.test_lan_publication import config,reference_book
from tests.test_lan_export import assessment


def setup_app(tmp_path):
    from app.lan_publication import SnapshotPublisher
    from app.lan_server import create_lan_app
    assets=tmp_path/'assets';assets.mkdir()
    for name in ['lan.html','lan.js','lan.css','score-ui.js','score.css']:(assets/name).write_text('只读网页',encoding='utf-8')
    book=tmp_path/'月参考.xlsx';reference_book(book)
    setting={**config(tmp_path),'monthly_reference':{'workbook_path':str(book)}}
    publisher=SnapshotPublisher(tmp_path,setting,builder=lambda:{'schema':'supply-lan-v1','generated_at':'2026-11-12','assessment':assessment()},automation_reader=lambda:{})
    assert publisher.refresh()
    return create_lan_app(publisher,assets,setting,version='test-version'),publisher


def test_lan_is_read_only_and_cannot_reach_admin_or_arbitrary_files(tmp_path):
    app,publisher=setup_app(tmp_path)
    with TestClient(app,base_url='http://192.168.40.152:8765',client=('192.168.40.27',50000)) as c:
        assert c.get('/').status_code==200
        assert c.get('/api/view').json()['publication_version']==publisher.current_version()
        assert c.get('/api/health').json()['version']=='test-version'
        assert c.get('/downloads/monthly.xlsx',params={'v':publisher.current_version()}).content==publisher.download().read_bytes()
        assert c.get('/api/status').status_code==404
        assert c.get('/api/automation').status_code==404
        assert c.get('/api/assessment-ledger').status_code==404
        assert c.post('/api/jobs',json={}).status_code==405
        assert c.post('/api/shutdown').status_code==405
        assert c.get('/downloads/monthly.xlsx',params={'v':'../../private'}).status_code==404
        assert c.get('/results.sqlite3').status_code==404
        assert c.get('/api/view',headers={'host':'attacker.example'}).status_code==403


def test_outside_subnet_and_forwarded_headers_cannot_bypass_peer_check(tmp_path):
    app,publisher=setup_app(tmp_path)
    with TestClient(app,base_url='http://192.168.40.152:8765',client=('10.1.1.2',50000)) as c:
        assert c.get('/api/view',headers={'x-forwarded-for':'192.168.40.27'}).status_code==403
    with TestClient(app,base_url='http://127.0.0.1:8765',client=('127.0.0.1',50000)) as c:
        assert c.get('/api/view').status_code==200


def test_score_assets_and_management_redirect_never_expose_token(tmp_path):
    import json
    app,publisher=setup_app(tmp_path)
    (tmp_path/'运行状态.json').write_text(json.dumps(dict(port=45678,token='secret')),encoding='utf-8')
    with TestClient(app,base_url='http://127.0.0.1:8765',client=('127.0.0.1',50000)) as c:
        for name in ('score-ui.js','score.css'):assert c.get('/'+name).status_code==200
        r=c.get('/manage?section=special',follow_redirects=False)
        assert r.headers['location']=='http://127.0.0.1:45678/score-management#special-adjustments'
        assert 'secret' not in r.text
    with TestClient(app,base_url='http://192.168.40.152:8765',client=('192.168.40.27',50000)) as c:
        r=c.get('/manage?section=special')
        assert '发布看板的电脑' in r.text and '45678' not in r.text and 'secret' not in r.text
