from copy import deepcopy
from pathlib import Path
import pyarrow as pa
import pyarrow.parquet as pq
from app.p0_supplements import build_supplement, apply_supplement, save_supplement


def test_shortage_p0_uses_independent_sku_sets_and_preserves_overall(tmp_path):
    details={}
    for role,rows in {
        'web_supply':[dict(牵牛花sku='1',identity='partner',supplier='甲',owner='张',p0=False),dict(牵牛花sku='1',identity='partner',supplier='甲',owner='张',p0=False),dict(牵牛花sku='2',identity='pending',supplier='乙',owner='李',p0=False)],
        'web_shortage':[dict(牵牛花sku='1',identity='partner',supplier='甲',owner='张',p0=False,一级分类='链接异常',二级分类='库存不足')],
    }.items():
        p=tmp_path/(role+'.parquet');pq.write_table(pa.Table.from_pylist(rows),p);details[role]=str(p)
    original=dict(business_date='2026-11-01',details=details,metrics=[dict(key='partner',p0=False,numerator=1,denominator=1,rate=1),dict(key='partner_p0',p0=True,numerator=None,denominator=None,rate=None)],supplier_rows=[dict(supplier='甲',owner='张',identity='partner',p0=False)],owner_rows=[],provenance={'p0_status':'待清单'})
    before=deepcopy(original)
    p0=dict(id='v1',month='2026-11',skus=['1'],source_hash='source')
    supplement=build_supplement('base','shortage',original,p0,tmp_path/'supplement')
    save_supplement(tmp_path,'base',supplement)
    result=apply_supplement(original,tmp_path,'base')
    assert original==before
    assert next(m for m in result['metrics'] if m['key']=='partner')==before['metrics'][0]
    assert next(m for m in result['metrics'] if m['key']=='partner_p0')['denominator']==1
    assert next(m for m in result['metrics'] if m['key']=='partner_p0')['numerator']==1
    assert result['provenance']['p0_status']=='已提供'
    assert pq.read_table(result['details']['web_supply'])['p0'].to_pylist()==[True,True,False]
    changed=deepcopy(original);changed['metrics'][0]['rate']=.2
    assert apply_supplement(changed,tmp_path,'base')==changed


def test_procurement_p0_includes_only_included_transactions(tmp_path):
    path=tmp_path/'procurement.parquet'
    pq.write_table(pa.Table.from_pylist([dict(sku='1',p0=False,channel='web',identity='partner',supplier='甲',owner='张',included=True,amount='12.30'),dict(sku='1',p0=False,channel='web',identity='partner',supplier='甲',owner='张',included=False,amount='999')]),path)
    data=dict(business_date='2026-11-01',metrics=[],supplier_rows=[],owner_rows=[],details={'procurement':str(path)},provenance={})
    s=build_supplement('base','procurement',data,dict(id='v',month='2026-11',skus=['1'],source_hash='h'),tmp_path/'out')
    assert next(m for m in s['metrics'] if m['key']=='procurement_p0')['amount']=='12.30'


def test_timeliness_p0_uses_saved_status_without_reinterpreting_rule(tmp_path):
    p=tmp_path/'orders.parquet';pq.write_table(pa.Table.from_pylist([dict(mtSku='1',p0=False,identity='partner',supplier='甲',owner='张',备注状态='准时发货'),dict(mtSku='1',p0=False,identity='partner',supplier='甲',owner='张',备注状态='超时发货')]),p)
    data=dict(business_date='2026-11-01',metrics=[],supplier_rows=[],owner_rows=[],details={'timeliness_orders':str(p)},provenance={})
    s=build_supplement('base','timeliness',data,dict(id='v',month='2026-11',skus=['1'],source_hash='h'),tmp_path/'out')
    m=next(m for m in s['metrics'] if m['key']=='timeliness_p0')
    assert (m['numerator'],m['denominator'],m['rate'])==(1,2,.5)


def test_local_store_denominator_is_not_inferred_from_cross_store_deduplicated_supply(tmp_path):
    p=tmp_path/'local.parquet';pq.write_table(pa.Table.from_pylist([{'牵牛花sku':'1','p0':False,'门店名称':'甲店'}]),p)
    data=dict(business_date='2026-11-01',metrics=[],supplier_rows=[],owner_rows=[],details={'local_supply':str(p)},provenance={'store_count':2})
    s=build_supplement('base','shortage',data,dict(id='v',month='2026-11',skus=['1']),tmp_path/'out')
    m=next(m for m in s['metrics'] if m['key']=='local_store_p0')
    assert m['rate'] is None
    assert next(m for m in s['metrics'] if m['key']=='local_store_supply_count_p0')['rate'] is None


def test_supplier_p0_keeps_original_group_when_alias_has_multiple_supplier_numbers(tmp_path):
    p=tmp_path/'orders.parquet';pq.write_table(pa.Table.from_pylist([dict(mtSku='1',p0=False,identity='partner',supplier='同代号',owner='张',supplier_no=n,备注状态='准时发货') for n in ('001','002')]),p)
    data=dict(business_date='2026-11-01',metrics=[],supplier_rows=[dict(supplier='同代号',owner='张',identity='partner',supplier_no='',p0=False)],owner_rows=[],details={'timeliness_orders':str(p)},provenance={})
    s=build_supplement('base','timeliness',data,dict(id='v',month='2026-11',skus=['1']),tmp_path/'out')
    assert s['supplier_rows'][0]['denominator']==2
    assert s['supplier_rows'][0]['supplier_no']==''


def test_local_query_and_lan_snapshot_share_p0_supplement_without_changing_original(tmp_path):
    import json
    from app.storage import ResultStore
    from app.lan_snapshot import build_snapshot
    store=ResultStore(tmp_path/'results.sqlite3')
    data=dict(business_date='2026-11-01',details={},metrics=[dict(key='partner',p0=False,numerator=2,denominator=10,rate=.2)],supplier_rows=[],owner_rows=[],provenance={'p0_status':'待清单'})
    rid=store.save_result('shortage','2026-11-01',data,store.save_mapping({}),'v1',{})
    supplement=dict(source_result_id=rid,source_hash=__import__('app.p0_supplements',fromlist=['digest']).digest(data),p0_version='nov',month='2026-11',count=1,metrics=[dict(key='partner_p0',p0=True,numerator=1,denominator=2,rate=.5)],supplier_rows=[],owner_rows=[],details={})
    save_supplement(tmp_path,rid,supplement)
    assert store.get_result('shortage','2026-11-01')['p0_version']=='nov'
    snapshot=build_snapshot(store.path,tmp_path/'settings.json',today='2026-11-02')
    assert snapshot['metrics']['shortage']['p0_status']=='已提供'
    assert next(m for m in snapshot['days'][0]['metrics'] if m['key']=='partner_p0')['rate']==.5
    with store.connect() as c:
        assert json.loads(c.execute('select data from results where id=?',(rid,)).fetchone()[0])==data
