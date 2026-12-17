from fastapi.testclient import TestClient
from openpyxl import load_workbook
from io import BytesIO
from app.server import create_app
from tests.test_feedback import content


def test_preview_commit_export_and_readonly_month_ledger(tmp_path):
    app=create_app(tmp_path)
    with TestClient(app,base_url='http://127.0.0.1') as c:
        assert c.get('/api/feedback').status_code==401
        c.headers['x-dashboard-token']=app.state.token
        p=c.post('/api/feedback/preview',params=dict(start='2026-10-12',end='2026-10-18',kind='period',filename='评分.xlsx'),content=content())
        assert p.status_code==200,p.text
        assert c.get('/api/feedback').json()==[]
        v=c.post('/api/feedback/commit',json={'preview_id':p.json()['preview_id']}).json()
        assert v['revision']==1
        assert c.get('/api/feedback/'+v['id']).json()['data']['scores'][0]['score']=='0'
        r=c.get('/api/feedback/'+v['id']+'/export');assert r.status_code==200
        w=load_workbook(BytesIO(r.content),read_only=True)
        assert w['供应商评分']['C2'].value=='0';w.close()
        assert c.get('/api/assessment-data',params={'month':'2026-10'}).json()['can_publish'] is False
        assert c.get('/api/assessment-ledger',params={'supplier_no':'XNS-1'}).json()['balance'] is None
        assert c.post('/api/assessment-ledger',json={'delta':100}).status_code in (404,405)
        assert c.get('/api/feedback?eligible=true').json()[0]['id']==v['id']
        assert c.post('/api/feedback/commit',json={'preview_id':v['preview_id'],'eligible':True}).status_code==400
        assert c.get('/api/assessment-data',params={'month':'not-a-month'}).status_code==400
