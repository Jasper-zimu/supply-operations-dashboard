from io import BytesIO
import time
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook


def sheet(codes):
    wb = Workbook(); ws = wb.active; ws.append(['商品SKU编码'])
    for code in codes: ws.append([code])
    stream = BytesIO(); wb.save(stream); return stream.getvalue()


def client(tmp_path):
    from app.server import create_app
    app = create_app(tmp_path)
    c = TestClient(app, base_url='http://127.0.0.1')
    c.headers['X-Dashboard-Token'] = app.state.token
    return c


def test_supplier_analysis_export_limits_srm_overall_and_keeps_p0_goods(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    detail=tmp_path/'srm.parquet'
    pq.write_table(pa.Table.from_pylist([
        {'supplier':'甲商','owner':'甲','identity':'partner','p0':True,'sku':'001'},
        {'supplier':'甲商','owner':'甲','identity':'partner','p0':False,'sku':'002'},
        {'supplier':'未知商','owner':'待匹配','identity':'pending','p0':False,'sku':'003'},
        {'supplier':'链接商','owner':'乙','identity':'link','p0':False,'sku':'004'},
    ]),detail)
    rows=[{'supplier':'甲商','owner':'甲','identity':'partner','p0':False,'numerator':2,'denominator':2},
          {'supplier':'甲商','owner':'甲','identity':'partner','p0':True,'numerator':1,'denominator':1},
          {'supplier':'未知商','owner':'待匹配','identity':'pending','p0':False}]
    with client(tmp_path/'db') as c:
        s=c.app.state.store;m=s.save_mapping({'status':'保存的SRM身份'})
        original=s.save_result('shortage','2026-10-22',{'metrics':[],'supplier_rows':rows,'details':{'web_shortage':str(detail)}},m,'r1',{})
        # 日报仅P0状态不得影响供应商页导出；该页只隐藏P0汇总行，整体明细仍含P0。
        response=c.get('/api/export?date=2026-10-22&scope=srm_suppliers&p0=only')
        assert response.status_code==200,response.text
        wb=load_workbook(BytesIO(response.content),read_only=True)
        summary=list(wb['供应商汇总'].values)
        assert len(summary)==2
        saved_summary=dict(zip(summary[0],summary[1]))
        assert saved_summary['supplier']=='甲商' and saved_summary['p0'] is False and saved_summary['numerator']==2
        assert '指标汇总' not in wb.sheetnames
        details=list(wb['网采缺品明细'].values)
        assert {r[-1] for r in details[1:]}=={'001','002'}
        wb.close()
        assert s.get_result('shortage','2026-10-22')['id']==original
        assert s.get_result('shortage','2026-10-22')['data']['supplier_rows']==rows


def test_daily_srm_owner_export_pivots_p0_columns_and_ignores_other_identities(tmp_path):
    with client(tmp_path) as c:
        s=c.app.state.store;m=s.save_mapping({})
        metrics=[dict(key='total',label='总缺品率',p0=False,numerator=3,denominator=10),
                 dict(key='partner',label='集采商缺品率',p0=False,parent='web',level=3,numerator=1,denominator=4),
                 dict(key='partner_p0',label='集采商P0缺品率',p0=True,parent='web_p0',level=3,numerator=1,denominator=2)]
        owners=[dict(owner='甲',identity='partner',p0=False,numerator=1,denominator=4,rate=.25),
                dict(owner='甲',identity='partner',p0=True,numerator=1,denominator=2,rate=.5),
                dict(owner='乙',identity='pending',p0=False,numerator=2,denominator=3,rate=2/3)]
        s.save_result('shortage','2026-10-22',{'metrics':metrics,'owner_rows':owners,'supplier_rows':[],'details':{}},m,'r1',{})
        r=c.get('/api/export?date=2026-10-22&scope=srm_daily&daily_section=owner')
        assert r.status_code==200,r.text
        wb=load_workbook(BytesIO(r.content),read_only=True)
        values=list(wb['负责人指标'].values)
        assert len(values)==2
        row=dict(zip(values[0],values[1]))
        assert row['负责人']=='甲' and row['缺品率']==.25 and row['P0缺品率']==.5
        wb.close()
        r=c.get('/api/export?date=2026-10-22&scope=srm_daily&daily_section=core')
        wb=load_workbook(BytesIO(r.content),read_only=True)
        values=list(wb['指标汇总'].values);keys=[dict(zip(values[0],r))['key'] for r in values[1:]]
        assert set(keys)=={'partner','partner_p0'}
        wb.close()


def test_supplier_export_search_accepts_canonical_name_and_srm_number(tmp_path):
    rows=[dict(supplier='甲供应商',supplier_code='XNS-000001',identity='partner',p0=False),
          dict(supplier='乙供应商',supplier_code='XNS-000002',identity='partner',p0=False)]
    with client(tmp_path) as c:
        s=c.app.state.store;m=s.save_mapping({})
        s.save_result('shortage','2026-10-22',{'metrics':[],'supplier_rows':rows,'details':{}},m,'r1',{})
        for query in ('000001','甲供'):
            response=c.get('/api/export',params={'date':'2026-10-22','scope':'srm_suppliers','supplier_query':query})
            wb=load_workbook(BytesIO(response.content),read_only=True);values=list(wb['供应商汇总'].values)
            assert len(values)==2 and dict(zip(values[0],values[1]))['supplier']=='甲供应商'
            wb.close()


def test_health_public_but_private_api_and_remote_writes_blocked(tmp_path):
    from app.server import create_app
    app = create_app(tmp_path)
    with TestClient(app, base_url='http://127.0.0.1') as c:
        assert c.get('/api/health').json()['app'] == 'supply-dashboard'
        assert c.get('/api/status').status_code == 401
        c.headers['X-Dashboard-Token'] = app.state.token
        assert c.get('/api/status').json()['results'] == []
        assert c.post('/api/p0/commit', json={}, headers={'Origin':'https://evil.test'}).status_code == 403
        assert c.get('/api/status', headers={'Host':'evil.test'}).status_code == 403


def test_real_workbook_preview_commit_and_invalid_import_preserves_list(tmp_path):
    with client(tmp_path) as c:
        p = c.post('/api/p0/preview?month=2026-10&filename=p0.xlsx', content=sheet(['00123','1234567890123456789','00123'])).json()
        assert (p['raw_count'],p['unique_count'],p['duplicate_count']) == (3,2,1)
        first = c.post('/api/p0/commit', json={'preview_id':p['preview_id']}).json()
        assert first['count'] == 2
        assert c.post('/api/p0/preview?month=2026-10&filename=p0.xlsx', content=sheet(['1.23E+18'])).status_code == 400
        assert c.post('/api/p0/preview?month=2026-10&filename=p0.xlsx', content=sheet([1234567890123456789])).status_code == 400
        assert len(c.get('/api/p0').json()) == 1
        assert c.post('/api/p0/commit', json={'preview_id':'missing'}).status_code == 400


def test_original_history_and_filtered_export(tmp_path):
    with client(tmp_path) as c:
        store = c.app.state.store
        mapping = store.save_mapping({'owner':'甲'})
        data = {'metrics':[{'key':'all','label':'全部','numerator':1,'denominator':2,'rate':.5,'p0':False}],
            'supplier_rows':[{'supplier':'甲商','owner':'甲','numerator':1,'denominator':2,'rate':.5,'p0':False},{'supplier':'乙商','owner':'乙','numerator':0,'denominator':1,'rate':0,'p0':False}], 'details':{}, 'provenance':{}}
        first = store.save_result('shortage','2026-10-22',data,mapping,'r1',{})
        store.save_result('shortage','2026-10-22',{'metrics':[]},mapping,'r2',{},correction=True)
        assert c.get('/api/results?date=2026-10-22').json()['id'] == first
        response = c.get('/api/export?date=2026-10-22&supplier=甲商')
        assert response.status_code == 200
        wb = load_workbook(BytesIO(response.content),read_only=True)
        assert '甲商' in str(list(wb['供应商汇总'].values))
        assert '乙商' not in str(list(wb['供应商汇总'].values))
        assert '来源版本' in wb.sheetnames


def test_failed_worker_preserves_published_history_and_restart_marks_interrupted(tmp_path):
    from app.jobs import JobManager, execute_job
    from app.storage import ResultStore
    store = ResultStore(tmp_path/'results.sqlite3')
    m = store.save_mapping({})
    original = store.save_result('shortage','2026-10-22',{},m,'r1',{})
    manager = JobManager(store,tmp_path)
    job = manager.submit({'business_date':'2026-10-22','correction':True})
    def broken(*a,**kw): raise ValueError('源文件损坏')
    execute_job(store,tmp_path,job['id'],engine=broken)
    assert manager.get(job['id'])['status'] == 'failed'
    assert '源文件损坏' in manager.get(job['id'])['error']
    assert store.get_result('shortage','2026-10-22')['id'] == original
    with store.connect() as conn: conn.execute("UPDATE jobs SET status='running' WHERE id=?",(job['id'],))
    JobManager(store,tmp_path)
    assert manager.get(job['id'])['status'] == 'interrupted'


def test_parquet_export_filters_all_detail_rows_and_splits_sheets(tmp_path,monkeypatch):
    import polars as pl
    import app.export as exporter
    detail=tmp_path/'details.parquet'
    pl.DataFrame({'supplier':['甲商','甲商','乙商','甲商'],'owner':['甲','甲','乙','甲'],'p0':[True,False,True,True],'sku':['001','002','003','004']}).write_parquet(detail)
    with client(tmp_path/'db') as c:
        store=c.app.state.store; mapping=store.save_mapping({'owner':'甲'})
        store.save_result('shortage','2026-10-22',{'metrics':[],'supplier_rows':[],'details':{'web_shortage':str(detail)}},mapping,'r1',{})
        monkeypatch.setattr(exporter,'MAX_ROWS',2)
        response=c.get('/api/export?date=2026-10-22&supplier=甲商&p0=only')
        assert response.status_code==200
        wb=load_workbook(BytesIO(response.content),read_only=True)
        pages=[list(wb[n].values) for n in wb.sheetnames if n.startswith('网采缺品明细')]
        assert len(pages)==2
        assert [r[-1] for p in pages for r in p[1:]]==['001','004']


def test_real_engine_spawn_job_publishes_and_restart_retains_result(tmp_path):
    import runpy
    sample=runpy.run_path(str(__import__('pathlib').Path(__file__).with_name('test_shortage.py')))['ShortageTests']()
    sample.setUp()
    try:
        with client(tmp_path) as c:
            response=c.post('/api/jobs',json=sample.inputs)
            assert response.status_code==200,response.text
            identity=response.json()['id']
            deadline=time.monotonic()+30
            while time.monotonic()<deadline:
                state=c.get('/api/jobs/'+identity).json()
                if state['status'] in ('succeeded','failed','interrupted'): break
                time.sleep(.1)
            assert state['status']=='succeeded',state
            result=c.get('/api/results?date=2026-10-22').json()
            assert result['data']['provenance']['p0_status']=='待清单'
            assert result['mapping']['status']=='恢复候选，待核查'
            original=result['id']
        with client(tmp_path) as c:
            assert c.get('/api/results?date=2026-10-22').json()['id']==original
    finally: sample.tearDown()


def test_invalid_workbook_and_wrong_json_types_return_clear_errors(tmp_path):
    from zipfile import ZipFile
    with client(tmp_path) as c:
        stream=BytesIO()
        with ZipFile(stream,'w') as z: z.writestr('nonsense.txt','bad workbook')
        assert c.post('/api/p0/preview?month=2026-10&filename=bad.xlsx',content=stream.getvalue()).status_code==400
        inputs=dict(business_date=123,snapshot_date='2026-10-23',mapping_date='2026-10-22',plan_path='missing',master_path='missing',supply_path='missing',rules_path='missing')
        assert c.post('/api/jobs',json=inputs).status_code==400


def test_static_token_injection_traversal_and_query_token_scope(tmp_path):
    from app.server import create_app
    front=tmp_path/'frontend'; front.mkdir()
    (front/'index.html').write_text('<meta name="api-token" content="__API_TOKEN__">',encoding='utf-8')
    app=create_app(tmp_path/'data',front)
    with TestClient(app,base_url='http://localhost') as c:
        page=c.get('/')
        assert app.state.token in page.text
        assert "frame-ancestors 'none'" in page.headers['Content-Security-Policy']
        assert c.get('/api/status?token='+app.state.token).status_code==401
        assert c.get('/../data/results.sqlite3').status_code==404
        assert c.post('/api/p0/commit',json={},headers={'X-Dashboard-Token':app.state.token,'Origin':'http://localhost:9999'}).status_code==403


def test_export_exclude_only_hides_p0_subrows_and_keeps_overall_detail(tmp_path):
    import polars as pl
    detail=tmp_path/'web.parquet'
    pl.DataFrame({'supplier':['甲商','甲商'],'owner':['甲','甲'],'p0':[True,False],'sku':['001','002']}).write_parquet(detail)
    with client(tmp_path/'db') as c:
        store=c.app.state.store; mapping=store.save_mapping({})
        store.save_result('shortage','2026-10-22',{'metrics':[
            {'key':'web','numerator':2,'denominator':2,'p0':False},
            {'key':'web_p0','numerator':1,'denominator':1,'p0':True}],
            'supplier_rows':[],'details':{'web_shortage':str(detail)}},mapping,'r1',{})
        response=c.get('/api/export?date=2026-10-22&p0=exclude')
        wb=load_workbook(BytesIO(response.content),read_only=True)
        assert [r[-1] for r in list(wb['网采缺品明细'].values)[1:]]==['001','002']
        metrics=list(wb['指标汇总'].values)
        assert [r[metrics[0].index('key')] for r in metrics[1:]]==['web']
        assert '仅隐藏P0子行' in str(list(wb['来源版本'].values))
        only=load_workbook(BytesIO(c.get('/api/export?date=2026-10-22&p0=only').content),read_only=True)
        assert [r[-1] for r in list(only['网采缺品明细'].values)[1:]]==['001']


@pytest.mark.parametrize('invalid',[123,[],{},False,'relative.xlsx'])
def test_optional_srm_history_path_requires_local_absolute_file(tmp_path,invalid):
    with client(tmp_path/'db') as c:
        source=tmp_path/'input.xlsx'; source.write_bytes(b'x')
        inputs=dict(business_date='2026-10-22',snapshot_date='2026-10-23',mapping_date='2026-10-22',
                    plan_path=str(source),master_path=str(source),supply_path=str(source),rules_path=str(source),srm_history_path=invalid)
        response=c.post('/api/jobs',json=inputs)
        assert response.status_code==400,response.text
        assert 'srm_history_path' in response.json()['detail']


def test_p0_upload_prefers_explicit_p0_sheet_and_product_sku_column(tmp_path):
    wb=Workbook(); other=wb.active; other.title='其他清单'; other.append(['sku','SKU']); other.append(['bad','bad'])
    ws=wb.create_sheet('P0商品标签'); ws.append(['商品SKU编码','商品编号','采购SKU']); ws.append(['00123','999','888'])
    stream=BytesIO();wb.save(stream)
    with client(tmp_path) as c:
        response=c.post('/api/p0/preview?month=2026-10&filename=p0.xlsx',content=stream.getvalue())
        assert response.status_code==200,response.text
        assert response.json()['sample']==['00123']
        assert response.json()['sheet']=='P0商品标签'


def test_real_p0_1027_workbook_imports_2107_text_skus(tmp_path):
    from pathlib import Path
    source=Path(__file__).resolve().parents[1]/'核对资料/P0与日趋势核对_20261027/输入快照/清单1027.xlsx'
    if not source.exists(): pytest.skip('真实P0工作簿不在当前环境')
    with client(tmp_path) as c:
        response=c.post('/api/p0/preview?month=2026-10&filename=清单1027.xlsx',content=source.read_bytes())
        assert response.status_code==200,response.text
        preview=response.json()
        assert preview['unique_count']==2107
        assert preview['sheet']=='P0商品标签'
        commit=c.post('/api/p0/commit',json={'preview_id':preview['preview_id']})
        assert commit.json()['count']==2107
        assert all(isinstance(code,str) for code in c.app.state.store.get_p0(commit.json()['id'])['skus'])


def test_p0_workbook_allows_non_sku_auxiliary_sheet(tmp_path):
    wb=Workbook(); ws=wb.active; ws.append(['SKU']); ws.append(['00123'])
    wb.create_sheet('说明').append(['请按SKU列导入'])
    stream=BytesIO(); wb.save(stream)
    with client(tmp_path) as c:
        response=c.post('/api/p0/preview?month=2026-10&filename=p0.xlsx',content=stream.getvalue())
        assert response.status_code==200,response.text
        assert response.json()['sku_column']=='1'


def test_canonical_supplier_export_includes_all_source_names(tmp_path):
    import polars as pl
    detail=tmp_path/'group.parquet'
    pl.DataFrame({'supplier':['A','A','B'],'供应商名称':['甲店一','甲店二','乙店'],'owner':['甲','甲','乙'],'p0':[False,True,False],'sku':['1','2','3']}).write_parquet(detail)
    with client(tmp_path/'db') as c:
        store=c.app.state.store; mapping=store.save_mapping({})
        store.save_result('shortage','2026-10-22',{'metrics':[],'supplier_rows':[{'supplier':'A','owner':'甲','numerator':2,'denominator':2,'p0':False}],'details':{'web_shortage':str(detail)}},mapping,'r1',{})
        response=c.get('/api/export?date=2026-10-22&supplier=A&p0=exclude')
        wb=load_workbook(BytesIO(response.content),read_only=True)
        rows=list(wb['网采缺品明细'].values)
        assert [r[rows[0].index('供应商名称')] for r in rows[1:]]==['甲店一','甲店二']


def test_metric_result_isolation_and_latest_reference_bundle(tmp_path):
    with client(tmp_path) as c:
        s=c.app.state.store;m=s.save_mapping({})
        ids={metric:s.save_result(metric,day,{'metrics':[]},m,'test',{}) for metric,day in [('shortage','2026-10-22'),('timeliness','2026-10-20'),('refund','2026-09-23'),('procurement','2026-10-23')]}
        assert c.get('/api/results?date=2026-10-20&metric=timeliness').json()['id']==ids['timeliness']
        assert c.get('/api/results?date=2026-10-20').json() is None
        assert c.get('/api/results?date=2026-10-20&metric=invalid').status_code==400
        b=c.get('/api/metric-results?date=2026-10-22').json()
        assert b['timeliness']['business_date']=='2026-10-20'
        assert b['procurement'] is None
        assert b['refund']['business_date']=='2026-09-23'
        assert c.get('/api/results?date=2026-10-22&metric=timeliness&version='+ids['shortage']).json() is None


def test_order_job_requires_mature_snapshot_and_explicit_mapping(tmp_path):
    f=tmp_path/'source.xlsx';f.write_bytes(b'input')
    with client(tmp_path/'db') as c:
        body=dict(metric='timeliness',business_date='2026-10-20',observation_date='2026-10-22',orders_path=str(f),mapping_path=str(f),mapping_date='2026-10-20')
        assert c.post('/api/jobs',json=body).status_code==400
        body['observation_date']='2026-10-23'
        body['mapping_path']=''
        assert c.post('/api/jobs',json=body).status_code==400


def test_order_owner_export_uses_amount_or_order_units(tmp_path):
    from app.export import create_export
    for metric,expected in [('procurement','采购净金额'),('timeliness','准时订单SKU数'),('refund','商责退款金额')]:
        result=dict(id='r',metric=metric,business_date='2026-10-20',mapping_version='m',rule_version='v',data=dict(owner_rows=[dict(owner='甲',identity='partner',p0=False,amount='12.30',numerator='1.20',denominator='20.00',rate=.06)],details={}))
        path=create_export(result,tmp_path,scope='srm_daily',daily_section='owner')
        wb=load_workbook(path,read_only=True);headers=next(wb['负责人指标'].values)
        assert expected in headers
        assert not any('缺品SKU' in str(h) for h in headers)
        wb.close()


def test_order_job_saves_separate_metric_and_actual_rule_version(tmp_path):
    from app.storage import ResultStore
    from app.jobs import JobManager,execute_job
    s=ResultStore(tmp_path/'result.sqlite3');manager=JobManager(s,tmp_path)
    def engine(inputs,output_dir,p0_skus=None,progress=None):
        return dict(mapping={},metrics=[],details={},provenance={'engine_version':'timeliness-checked-rule'})
    job=manager.submit(dict(metric='timeliness',business_date='2026-10-20'))
    execute_job(s,tmp_path,job['id'],engine=engine)
    assert manager.get(job['id'])['status']=='succeeded'
    assert s.get_result('shortage','2026-10-20') is None
    assert s.get_result('timeliness','2026-10-20')['rule_version']=='timeliness-checked-rule'


def test_refund_export_keeps_p0_hidden_as_in_page(tmp_path):
    with client(tmp_path) as c:
        s=c.app.state.store;m=s.save_mapping({})
        data=dict(owner_rows=[dict(owner='甲',identity='partner',p0=False,numerator='1',denominator='10',rate=.1)],details={})
        s.save_result('refund','2026-09-23',data,m,'r',{})
        response=c.get('/api/export?metric=refund&date=2026-09-23&scope=srm_daily&daily_section=owner')
        wb=load_workbook(BytesIO(response.content),read_only=True)
        assert not any('P0' in str(h) for h in next(wb['负责人指标'].values))
        wb.close()
