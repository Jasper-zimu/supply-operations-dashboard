from io import BytesIO
from time import monotonic,sleep
import json
import pyarrow as pa
import pyarrow.parquet as pq
from openpyxl import load_workbook
from tests.test_api import client
from tests.test_presentation import seed


def wait(c,identity):
    end=monotonic()+10
    while monotonic()<end:
        r=c.get('/api/detail-exports/'+identity);assert r.status_code==200
        value=r.json()
        if value['status'] in ('succeeded','failed','interrupted'):return value
        sleep(.02)
    raise AssertionError('明细导出没有在测试窗口内完成')


def test_async_detail_export_filters_link_and_retains_hidden_p0_goods(tmp_path):
    file=tmp_path/'orders.parquet'
    pq.write_table(pa.Table.from_pylist([
        dict(supplier='链接甲',owner='甲',identity='pending',supplier_no='XNS-1',p0=True,channel='web',sku='001',order_no='01',amount='9.875',included=True,source_values='[]',secret_source='保留原字段'),
        dict(supplier='集采乙',owner='乙',identity='partner',supplier_no='XNS-2',p0=False,channel='web',sku='002',order_no='02',amount='10',included=True,source_values='[]',secret_source='其他'),
        dict(supplier='地采',owner='甲',identity='pending',supplier_no='',p0=False,channel='local',sku='003',order_no='03',amount='5',included=True,source_values='[]',secret_source='其他'),
    ]),file)
    with client(tmp_path/'db') as c:
        seed(c.app.state.store,'procurement',details={'procurement':str(file)})
        before=c.app.state.store.list_results()
        r=c.post('/api/detail-exports',json={'mode':'single','metric':'procurement','start':'2026-10-28','end':'2026-10-28','view':'daily','channel':'link','p0':'exclude','fields':'common'})
        assert r.status_code==200
        job=wait(c,r.json()['id']);assert job['status']=='succeeded',job
        data=c.get('/api/detail-exports/'+job['id']+'/download')
        wb=load_workbook(BytesIO(data.content),read_only=True)
        sheet=wb['采购明细'];rows=list(sheet.values);row=dict(zip(rows[0],rows[1]))
        assert len(rows)==2 and row['SKU']=='001' and row['净金额']=='9.875'
        assert row['展示分类']=='网采链接' and row['原保存身份']=='pending' and row['P0'] is True
        assert 'secret_source' not in rows[0]
        assert '来源与版本' in wb.sheetnames and '导出清单' in wb.sheetnames
        wb.close();assert c.app.state.store.list_results()==before


def test_all_metrics_full_fields_long_text_lossless_and_sheet_split(tmp_path,monkeypatch):
    import app.detail_exports as module
    monkeypatch.setattr(module,'MAX_DATA_ROWS',2)
    file=tmp_path/'data.parquet';long='原始字段'*10000
    records=[dict(identity='partner',supplier='甲',supplier_no='XNS-1',owner='甲',p0=False,channel='web',sku=str(i),amount='1',source_values=long,custom='全量保留') for i in range(3)]
    pq.write_table(pa.Table.from_pylist(records),file)
    with client(tmp_path/'db') as c:
        seed(c.app.state.store,'procurement',details={'procurement':str(file)})
        job=c.post('/api/detail-exports',json={'mode':'all','start':'2026-10-28','end':'2026-10-28','view':'daily','channel':'all','p0':'all','fields':'full'}).json()
        result=wait(c,job['id']);assert result['status']=='succeeded',result
        wb=load_workbook(BytesIO(c.get('/api/detail-exports/'+job['id']+'/download').content),read_only=True)
        assert '采购明细_2' in wb.sheetnames
        assert 'custom' in next(wb['采购明细'].values)
        chunks=[r for name in wb.sheetnames if name.startswith('长文本') for r in list(wb[name].values)[1:] if r[0]=='采购明细' and r[1]==2 and r[2]=='source_values']
        assert ''.join(r[-1] for r in chunks)==long
        assert result['row_count']==3 and result['warnings']
        wb.close()


def test_missing_saved_details_fails_without_publishing_partial_file(tmp_path):
    with client(tmp_path) as c:
        seed(c.app.state.store,'procurement',details={'procurement':str(tmp_path/'missing.parquet')})
        job=c.post('/api/detail-exports',json={'mode':'single','metric':'procurement','start':'2026-10-28','end':'2026-10-28','view':'daily','channel':'all','p0':'all','fields':'common'}).json()
        result=wait(c,job['id']);assert result['status']=='failed'
        assert c.get('/api/detail-exports/'+job['id']+'/download').status_code==409


def test_supplier_owner_selects_subject_then_keeps_its_other_metric_history(tmp_path):
    files={}
    for metric,owner in [('procurement','甲'),('refund','乙')]:
        path=tmp_path/(metric+'.parquet')
        pq.write_table(pa.Table.from_pylist([dict(identity='partner',supplier='甲供应商',supplier_no='XNS-1',supplier_id='1',owner=owner,p0=False,channel='web',sku='001',amount='1')]),path);files[metric]=str(path)
    with client(tmp_path/'db') as c:
        supplier=dict(identity='partner',supplier='甲供应商',supplier_no='XNS-1',supplier_id='1',p0=False,rate=.1)
        seed(c.app.state.store,'procurement',details={'procurement':files['procurement']},suppliers=[{**supplier,'owner':'甲'}])
        seed(c.app.state.store,'refund',details={'refund_orders':files['refund']},suppliers=[{**supplier,'owner':'乙'}])
        job=c.post('/api/detail-exports',json={'mode':'all','start':'2026-10-28','end':'2026-10-28','view':'supplier','owner':'乙','query':'甲供应商','fields':'common'}).json()
        result=wait(c,job['id']);assert result['status']=='succeeded',result
        wb=load_workbook(BytesIO(c.get('/api/detail-exports/'+job['id']+'/download').content),read_only=True)
        assert '采购明细' in wb.sheetnames
        assert len(list(wb['采购明细'].values))==2
        wb.close()


def test_legitimate_empty_refund_with_minimal_saved_schema_exports_zero_rows(tmp_path):
    path=tmp_path/'empty.parquet';pq.write_table(pa.table({'business_date':pa.array([],type=pa.string())}),path)
    with client(tmp_path/'db') as c:
        seed(c.app.state.store,'refund',details={'refund_orders':str(path)})
        job=c.post('/api/detail-exports',json={'mode':'all','start':'2026-10-28','end':'2026-10-28','view':'daily','fields':'common'}).json()
        result=wait(c,job['id']);assert result['status']=='succeeded',result
        assert result['row_count']==0
        wb=load_workbook(BytesIO(c.get('/api/detail-exports/'+job['id']+'/download').content),read_only=True)
        assert '商责退款明细' in wb.sheetnames and len(list(wb['商责退款明细'].values))==1
        wb.close()


def test_real_timeliness_and_refund_channel_fields_never_leak_local_into_web():
    from app.detail_exports import matched
    options=dict(view='daily',channel='partner',p0='all',owner='',query='',section='core')
    assert not matched({'identity':'partner','采购渠道':'本地线下'},'timeliness_excluded',options)
    assert not matched({'identity':'partner','channel':'产地直发'},'refund_orders',options)
    assert matched({'identity':'partner','采购渠道':'1688'},'timeliness_orders',options)
    assert matched({'identity':'partner','channel':'PDD'},'refund_orders',options)


def test_requested_saved_revision_must_belong_to_same_observation_day(tmp_path):
    with client(tmp_path) as c:
        store=c.app.state.store;m=store.save_mapping({})
        identity=store.save_result('procurement','2026-10-27',{'metrics':[],'details':{},'provenance':{'observation_date':'2026-10-29'}},m,'r',{})
        response=c.post('/api/detail-exports',json={'mode':'single','metric':'procurement','start':'2026-10-28','end':'2026-10-28','versions':{'2026-10-28|procurement':identity}})
        assert response.status_code==400
