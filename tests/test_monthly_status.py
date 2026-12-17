import json
from app.storage import ResultStore
from app.feedback import FeedbackStore
from app.server import create_app
from fastapi.testclient import TestClient

def test_preparation_state_is_not_a_formal_month_report(tmp_path):
    folder=tmp_path/'monthly_preparation/2026-10';folder.mkdir(parents=True)
    (folder/'shortage_progress.json').write_text(json.dumps({'month':'2026-10','status':'中立事实准备中','completed_days':{'2026-10-01':{}}}),encoding='utf-8')
    app=create_app(tmp_path);client=TestClient(app,base_url='http://localhost',headers={'x-dashboard-token':app.state.token})
    r=client.get('/api/assessment-data?month=2026-10').json()
    assert r['shortage_preparation']['completed_days']==1
    assert not r['shortage_preparation']['can_publish'] and not r['can_publish']
    assert r['metrics']['shortage']['report_id'] is None
    assert r['order_calculator']['refund_payment_window']==['2026-09-01','2026-10-01']
    assert not r['order_calculator']['can_publish']
