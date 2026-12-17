from tests.test_api import client

def test_dashboard_day_exact_offsets_latest_revision_and_no_stale_fallback(tmp_path):
    with client(tmp_path) as c:
        store=c.app.state.store; mapping=store.save_mapping({})
        def save(metric,day,**kw):
            return store.save_result(metric,day,{'metrics':[],'provenance':{'observation_date':kw.pop('observation','2026-10-28')}},mapping,'test',{},**kw)
        old=save('shortage','2026-10-27')
        new=save('shortage','2026-10-27',correction=True)
        save('timeliness','2026-10-25');save('refund','2026-09-28')
        save('procurement','2026-10-26')
        r=c.get('/api/dashboard-days?date=2026-10-28&days=2')
        assert r.status_code==200
        days=r.json();assert [d['dashboard_date'] for d in days]==['2026-10-27','2026-10-28']
        last=days[-1]['results'];assert last['shortage']['id']==new
        assert last['timeliness']['business_date']=='2026-10-25'
        assert last['refund']['business_date']=='2026-09-28'
        assert last['procurement'] is None
        assert days[0]['results']['procurement'] is None # 28日观察不可冒充27日
        assert c.get('/api/results?metric=shortage&date=2026-10-27').json()['id']==old
        assert c.get('/api/dashboard-days?date=2026-10-28&days=0').status_code==400

def test_daily_export_uses_dashboard_dates_and_keeps_business_provenance(tmp_path):
    from io import BytesIO
    from openpyxl import load_workbook
    with client(tmp_path) as c:
        s=c.app.state.store;m=s.save_mapping({})
        s.save_result('shortage','2026-10-27',{'metrics':[{'key':'partner','label':'集采商缺品率','p0':False,'rate':.1,'numerator':1,'denominator':10}],'provenance':{'snapshot_date':'2026-10-28'}},m,'test',{})
        r=c.get('/api/dashboard-export?date=2026-10-28&days=3')
        assert r.status_code==200
        wb=load_workbook(BytesIO(r.content),read_only=True)
        values=list(wb['日数据趋势'].values)
        assert values[0][-3:]==('2026-10-28','2026-10-27','2026-10-26')
        assert values[1][-3:]==(.1,None,None)
        assert '来源与版本' in wb.sheetnames
        wb.close()

def test_dashboard_days_only_queries_versions_in_requested_metric_windows(tmp_path, monkeypatch):
    with client(tmp_path) as c:
        store = c.app.state.store
        mapping = store.save_mapping({})
        result_id = store.save_result('procurement', '2026-11-19', {
            'metrics': [], 'provenance': {'observation_date': '2026-11-20'},
        }, mapping, 'test', {})
        def unexpected_history_scan():
            raise AssertionError('单日看板读取了整张历史版本表')
        monkeypatch.setattr(store, 'list_results', unexpected_history_scan)
        result = c.get('/api/dashboard-days?date=2026-11-20&days=1')
        assert result.status_code == 200
        assert result.json()[0]['results']['procurement']['id'] == result_id

def test_dashboard_startup_status_only_reads_result_references(tmp_path, monkeypatch):
    with client(tmp_path) as c:
        store = c.app.state.store
        result_id = store.save_result('procurement', '2026-11-19', {},
                                      store.save_mapping({}), 'test', {})
        def unexpected_history_scan():
            raise AssertionError('首页启动读取了完整历史元数据')
        monkeypatch.setattr(store, 'list_results', unexpected_history_scan)
        response = c.get('/api/status?summary=true')
        assert response.status_code == 200
        assert response.json()['results'] == [
            {'id': result_id, 'metric': 'procurement', 'business_date': '2026-11-19', 'revision': 1},
        ]
