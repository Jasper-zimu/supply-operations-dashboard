from fastapi.testclient import TestClient
from app.server import create_app


def test_period_query_is_read_only_and_token_protected(tmp_path):
    app = create_app(tmp_path)
    client = TestClient(app, base_url='http://localhost')
    assert client.get('/api/periods?kind=week&start=2026-10-05').status_code == 401
    response = client.get('/api/periods?kind=week&start=2026-10-05', headers={'x-dashboard-token': app.state.token})
    assert response.status_code == 200
    assert response.json()['assessment_eligible'] is False
    with app.state.store.connect() as c:
        assert c.execute('SELECT COUNT(*) FROM period_daily_contributions').fetchone()[0] == 0


def test_refresh_only_registers_saved_contributions_and_blocks_cross_site(tmp_path):
    app = create_app(tmp_path)
    client = TestClient(app, base_url='http://localhost')
    headers = {'x-dashboard-token': app.state.token}
    assert client.post('/api/periods/refresh', json={}, headers={**headers, 'origin': 'https://example.com'}).status_code == 403
    assert client.post('/api/periods/refresh', json={'month': '2026-10'}, headers=headers).status_code == 400
    response = client.post('/api/periods/refresh', json={}, headers=headers)
    assert response.status_code == 200 and response.json()['reran_daily'] is False
    assert app.state.jobs.list() == []


def test_invalid_or_future_period_is_rejected_and_export_works(tmp_path):
    app = create_app(tmp_path)
    client = TestClient(app, base_url='http://localhost', headers={'x-dashboard-token': app.state.token})
    assert client.get('/api/periods?kind=week&start=2026-10-01').status_code == 400
    assert client.get('/api/periods?kind=mtd&month=2026-10&as_of=2099-01-01').status_code == 400
    response = client.get('/api/periods/export?kind=mtd&month=2026-10')
    assert response.status_code == 200 and response.content.startswith(b'PK')
