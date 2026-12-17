from copy import deepcopy
from io import BytesIO
from openpyxl import load_workbook
import pyarrow as pa
import pyarrow.parquet as pq
from tests.test_api import client


def seed(store, metric='shortage', metrics=None, details=None, suppliers=None):
    mapping=store.save_mapping({'status':'历史归属候选'})
    business={'shortage':'2026-10-27','timeliness':'2026-10-25','procurement':'2026-10-27','refund':'2026-09-28'}[metric]
    return store.save_result(metric,business,{'metrics':metrics or [],'details':details or {},'supplier_rows':suppliers or [],'provenance':{'observation_date':'2026-10-28'}},mapping,'test',{})


def row(key,n,d,**kw):
    return dict(key=key,label=key,numerator=n,denominator=d,rate=n/d if d else None,p0=False,unit='rate',**kw)


def test_presentation_exact_dates_and_saved_results_unchanged(tmp_path):
    with client(tmp_path) as c:
        store=c.app.state.store
        identity=seed(store,metrics=[row('link',0,0),row('pending',2,5),row('partner',1,10)])
        before=deepcopy(store.get_result('shortage','2026-10-27',identity))
        response=c.get('/api/presentation-days?start=2026-10-27&end=2026-10-29')
        assert response.status_code==200
        ds=response.json()
        assert [d['dashboard_date'] for d in ds]==['2026-10-27','2026-10-28','2026-10-29']
        assert ds[0]['results']['shortage'] is None and ds[2]['results']['shortage'] is None
        result=ds[1]['results']['shortage']
        assert result['business_date']=='2026-10-27'
        link=next(r for r in result['data']['metrics'] if r['key']=='link')
        assert (link['numerator'],link['denominator'],link['rate'])==(2,5,.4)
        assert not any(r['key']=='pending' for r in result['data']['metrics'])
        assert store.get_result('shortage','2026-10-27',identity)==before
        assert c.get('/api/presentation-days?start=2026-10-29&end=2026-10-28').status_code==400


def test_link_shortage_uses_saved_sku_union_not_count_sum(tmp_path):
    paths={}
    for key,records in {'web_supply':[('link','A'),('link','B'),('pending','A'),('pending','C')], 'web_shortage':[('link','A'),('pending','A')]}.items():
        p=tmp_path/(key+'.parquet');pq.write_table(pa.Table.from_pylist([{'identity':i,'牵牛花sku':sku,'p0':False} for i,sku in records]),p);paths[key]=str(p)
    with client(tmp_path/'db') as c:
        seed(c.app.state.store,metrics=[row('link',1,2),row('pending',1,2)],details=paths)
        r=c.get('/api/presentation-days?start=2026-10-28&end=2026-10-28')
        assert r.status_code==200
        merged=next(x for x in r.json()[0]['results']['shortage']['data']['metrics'] if x['key']=='link')
        assert (merged['numerator'],merged['denominator'],merged['rate'])==(1,3,1/3)


def test_money_structure_and_export_use_same_view_and_ascending_dates(tmp_path):
    money=lambda k,v:dict(key=k,label=k,p0=False,unit='money',amount=v,rate=None)
    with client(tmp_path) as c:
        seed(c.app.state.store,'procurement',[money('procurement','100'),money('web','90'),money('partner','60'),money('link','10'),money('pending','20'),money('local','10')])
        r=c.get('/api/presentation-export?start=2026-10-27&end=2026-10-28&view=daily&channel=link&p0=exclude')
        assert r.status_code==200
        wb=load_workbook(BytesIO(r.content),read_only=True)
        data=list(wb['日数据趋势'].values)
        assert data[0][-2:]==('2026-10-27','2026-10-28')
        purchase=next(r for r in data[1:] if r[0]=='采购净金额')
        assert purchase[-2:]==(None,30)
        assert all('集采商' not in str(r[:2]) for r in data[1:])
        assert '来源与版本' in wb.sheetnames
        wb.close()


def test_supplier_export_columns_match_screen_and_owner_search_across_days(tmp_path):
    supplier=dict(identity='partner',p0=False,supplier='甲供应商',supplier_id='1',supplier_no='XNS-1',owner='甲',rate=.1)
    with client(tmp_path) as c:
        seed(c.app.state.store,'shortage',suppliers=[supplier])
        seed(c.app.state.store,'refund',suppliers=[{**supplier,'owner':'乙','rate':.02}])
        response=c.get('/api/presentation-export',params=dict(start='2026-10-28',end='2026-10-28',view='supplier',owner='乙',query='甲供应商'))
        wb=load_workbook(BytesIO(response.content),read_only=True);values=list(wb['供应商分析'].values)
        assert values[0]==('供应商','业务编号','负责人（保存归属）','2026-10-28 缺品率','2026-10-28 48H有效揽收率','2026-10-28 商责售后退款率','2026-10-28 采购净金额')
        assert values[1][0]=='甲供应商' and values[1][3]==.1 and values[1][5]==.02
        wb.close()


def test_export_visible_keys_respects_core_page_expansion_and_preserves_sources(tmp_path):
    with client(tmp_path) as c:
        seed(c.app.state.store,metrics=[row('partner',2,10),row('category:partner:链接异常:库存不足',1,10,parent='partner',dimension={'identity':'partner','category1':'链接异常','category2':'库存不足'})])
        response=c.post('/api/presentation-export',json={'start':'2026-10-28','end':'2026-10-28','view':'daily','section':'core','visible_keys':['shortage|category:partner:链接异常:库存不足']})
        assert response.status_code==200
        wb=load_workbook(BytesIO(response.content),read_only=True);values=list(wb['日数据趋势'].values)
        assert len(values)==2 and '库存不足' in values[1][1] and values[1][-1]==.1
        source=list(wb['来源与版本'].values)
        assert any('shortage' in str(r) or '缺品率' in str(r) for r in source)
        wb.close()
