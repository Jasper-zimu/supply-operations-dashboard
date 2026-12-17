from fastapi.testclient import TestClient
from app.server import create_app

def test_month_status_is_read_only_and_no_future_observation_is_fabricated(tmp_path):
    app=create_app(tmp_path);client=TestClient(app,base_url='http://127.0.0.1');headers={'X-Dashboard-Token':app.state.token}
    response=client.get('/api/monthly-workflow?month=2026-10',headers=headers)
    assert response.status_code==200
    data=response.json();assert data['month']=='2026-10' and not data['enabled']
    assert not (tmp_path/'monthly_workflow').exists()
    assert not data['comparison_available']

def test_web_cannot_upload_fake_observation_or_month_result(tmp_path):
    app=create_app(tmp_path);client=TestClient(app,base_url='http://127.0.0.1');headers={'X-Dashboard-Token':app.state.token}
    for body in ({'month':'2026-10','observation_date':'2026-11-07'},{'month':'2026-10','cohort':[]},{'month':'2026-10','metrics':{}}):
        assert client.post('/api/monthly-workflow/run',headers=headers,json=body).status_code==400
    assert client.post('/api/monthly-workflow/run',headers=headers,json={'month':'2026-10'}).status_code==400
    assert client.get('/api/monthly-workflow/comparison/export?month=2026-10',headers=headers).status_code==400
