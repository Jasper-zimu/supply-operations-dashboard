from datetime import datetime,timezone
from pathlib import Path
import pytest
from openpyxl import Workbook
from app.storage import ResultStore
from app.jobs import JobManager
from app.automation import AutomationManager,dashboard_business_dates,shanghai_clock


def setup(tmp_path,missing=()):
    w=Workbook();s=w.active;s.title='关键词';s.append(['关键词','一级分类','二级分类']);s.append(['库存','链接异常','库存不足']);w.save(tmp_path/'rules.xlsx')
    (tmp_path/'workbench_config.json').write_text('{}')
    store=ResultStore(tmp_path/'db.sqlite3');jobs=JobManager(store,tmp_path);seen=[]
    class Remote:
        def prepare(self,dt,metric,progress):
            seen.append(metric)
            if metric in missing:raise FileNotFoundError('等待新旧文件齐全')
            return dict(metric=metric,business_date=dashboard_business_dates(dt)[metric],observation_date=dt)
    m=AutomationManager(store,jobs,tmp_path,source_factory=lambda config,folder:Remote())
    m.configure(dict(enabled=True,start_date='2026-10-29',workbench_root=str(tmp_path),rules_path=str(tmp_path/'rules.xlsx')))
    return m,store,jobs,seen


def test_existing_results_and_inflight_not_recalculated_one_missing_independent(tmp_path):
    m,s,j,seen=setup(tmp_path,missing={'procurement'})
    mapping=s.save_mapping({});original=s.save_result('shortage','2026-10-28',{},mapping,'r1',{})
    m.run_once('2026-10-29');m.run_once('2026-10-29')
    assert len(j.list())==2
    assert seen.count('timeliness')==1 and 'shortage' not in seen
    assert s.get_result('shortage','2026-10-28')['id']==original
    runs={r['metric']:r for r in m.status()['runs']}
    assert runs['procurement']['status']=='waiting'
    assert runs['shortage']['status']=='skipped'


def test_engine_failure_requires_explicit_retry_and_settings_persist(tmp_path):
    m,s,j,seen=setup(tmp_path);m.run_once('2026-10-29')
    run=next(r for r in m.status()['runs'] if r['metric']=='timeliness')
    with s.connect() as c:c.execute("UPDATE jobs SET status='failed',error='字段不正确' WHERE id=?",(run['job_id'],))
    m.run_once('2026-10-29');assert len(j.list())==4
    assert next(r for r in m.status()['runs'] if r['metric']=='timeliness')['status']=='failed'
    m.retry('2026-10-29','timeliness');m.run_once('2026-10-29');assert len(j.list())==5
    new=AutomationManager(s,j,tmp_path,source_factory=lambda *_:None)
    assert new.status()['config']['enabled'] is True
    assert new.status()['config']['rules_path']!=str(tmp_path/'rules.xlsx')
    assert len(new.status()['runs'])==4


def test_dates_and_shanghai_boundary():
    assert dashboard_business_dates('2026-11-01')=={'shortage':'2026-10-31','timeliness':'2026-10-29','procurement':'2026-10-31','refund':'2026-10-02'}
    assert shanghai_clock(datetime(2026,10,28,23,0,tzinfo=timezone.utc)).strftime('%Y-%m-%d %H:%M')=='2026-10-29 07:00'


def test_config_date_range_and_secret_fields_rejected(tmp_path):
    m,s,j,_=setup(tmp_path)
    with pytest.raises(ValueError):m.configure({'password':'禁止保存'})
    with pytest.raises(ValueError):m.configure({'start_time':'25:99'})
    with pytest.raises(ValueError):m.retry('2026-10-28','timeliness')
    m.run_once('2026-10-28');assert j.list()==[]


def test_atomic_automatic_submit_reuses_queue_and_skips_published(tmp_path):
    m,s,j,_=setup(tmp_path)
    inputs=dict(metric='timeliness',business_date='2026-10-26')
    first=j.submit(inputs,only_missing=True);assert j.submit(inputs,only_missing=True)['id']==first['id']
    mapping=s.save_mapping({});s.save_result('timeliness','2026-10-26',{},mapping,'v',{})
    assert j.submit(inputs,only_missing=True) is None


def test_older_failed_run_outside_display_limit_is_not_retried(tmp_path):
    from datetime import date,timedelta
    m,s,j,seen=setup(tmp_path)
    m._put('2026-10-29','timeliness',status='failed',progress='需要人工核查')
    for offset in range(1,55):
        for metric in ('shortage','timeliness','procurement','refund'):
            m._put((date(2026,10,29)+timedelta(days=offset)).isoformat(),metric,status='waiting')
    m.run_once('2026-10-29');assert 'timeliness' not in seen
    m.retry('2026-10-29','timeliness')


def test_automation_api_is_protected_and_default_disabled(tmp_path):
    from fastapi.testclient import TestClient
    from app.server import create_app
    with TestClient(create_app(tmp_path),base_url='http://127.0.0.1') as c:
        assert c.get('/api/automation').status_code==401
        c.headers['x-dashboard-token']=c.app.state.token
        r=c.get('/api/automation');assert r.status_code==200 and r.json()['config']['enabled'] is False
        assert c.post('/api/automation/config',json={'password':'禁止保存'}).status_code==400
        assert c.post('/api/automation/run').status_code==400
