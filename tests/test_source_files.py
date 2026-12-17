from pathlib import Path
import json
import pytest
from openpyxl import Workbook
from app.xlsx_reader import iter_rows
from app.source_files import select_orders, write_merged_manifest, source_headers


def book(path, rows, extra=()):
    w=Workbook();w.active.title='订单1'
    for row in rows:w.active.append(row)
    if extra:
        s=w.create_sheet('订单2')
        for row in extra:s.append(row)
    w.save(path)


def test_order_pair_by_snapshot_coverage_and_new_prefix():
    old='env/prod/primateExcel/202610/29/order/export/file/'
    new='env/prod/procurementV2Excel/202610/29/order/export/file/'
    objects=[{'key':old+'支付时间订单详情20261022-20261028.xlsx','size':10},
             {'key':new+'新支付时间订单详情20261022-20261028.xlsx','size':20},
             {'key':old.replace('/29/','/28/')+'支付时间订单详情20261022-20261028.xlsx','size':1}]
    a,b=select_orders(objects,'2026-10-29','2026-10-26','payment')
    assert a['key'].startswith(old) and b['key'].startswith(new)
    with pytest.raises(FileNotFoundError,match='新旧'):
        select_orders(objects[:1],'2026-10-29','2026-10-26','payment')
    with pytest.raises(FileNotFoundError):
        select_orders(objects,'2026-10-29','2026-10-26','local')


def test_new_group_all_rows_old_unique_multiple_sheets_and_source_rows(tmp_path):
    h=['渠道订单编号','mtSku','值'];old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[h,['001','0002','旧应删除'],['001','旧SKU','同订单旧SKU不补'],['003','0004','旧保留']])
    book(new,[h,['001','0002','新1']],[h,['001','0002','新2']])
    target=write_merged_manifest(old,new,tmp_path/'merged.json',['渠道订单编号'])
    rows=list(iter_rows(target,required=h))
    assert [r['值'] for r in rows]==['新1','新2','旧保留']
    assert [r['_source_row'] for r in rows]==[2,2,4]
    assert rows[0]['_source_sheet']!=rows[1]['_source_sheet']
    assert rows[2]['_source_file']==str(old.resolve())
    assert source_headers(target,h)==h
    from app.inputs import fingerprint
    assert len(fingerprint(target,'orders')['sources'])==2
    book(new,[h,['1','2','被改写']])
    with pytest.raises(ValueError,match='指纹'):
        list(iter_rows(target,required=h))


def test_plan_duplicates_or_empty_keys_rejected_and_schema_mismatch(tmp_path):
    old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[['采购计划id','值'],['1','旧']])
    book(new,[['采购计划id','值'],['2','新'],['2','重复']])
    with pytest.raises(ValueError,match='重复'):
        write_merged_manifest(old,new,tmp_path/'plan.json',['采购计划id'],unique=True)
    book(new,[['采购计划id','值'],['','空']])
    with pytest.raises(ValueError,match='空'):
        write_merged_manifest(old,new,tmp_path/'plan.json',['采购计划id'],unique=True)
    book(new,[['采购计划id','不同字段'],['1','新']])
    with pytest.raises(ValueError,match='字段'):
        write_merged_manifest(old,new,tmp_path/'plan.json',['采购计划id'],unique=True)


def test_plain_json_fingerprint_remains_compatible(tmp_path):
    from app.inputs import fingerprint
    file=tmp_path/'history.json';file.write_text('{"tables":{}}',encoding='utf-8')
    assert fingerprint(file,'srm_history')['size']>0


def test_old_blank_order_key_is_retained_for_engine_filtering(tmp_path):
    h=['渠道订单编号','mtSku'];old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[h,['','sku']]);book(new,[h,['123','sku']])
    target=write_merged_manifest(old,new,tmp_path/'orders.json',h)
    assert len(list(iter_rows(target,required=h)))==2


def test_unpaid_new_blank_order_is_preserved_without_replacing_old(tmp_path):
    h=['渠道订单编号','mtSku','支付状态'];old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[h,['','sku','未支付']]);book(new,[h,['','sku','未支付']])
    target=write_merged_manifest(old,new,tmp_path/'orders.json',['渠道订单编号','mtSku'])
    assert len(list(iter_rows(target,required=h)))==2
    book(new,[h,['','sku','先款已支付']])
    with pytest.raises(ValueError,match='空'):
        write_merged_manifest(old,new,tmp_path/'paid.json',['渠道订单编号','mtSku'])


def test_merged_plan_first_flag_does_not_omit_later_new_sheet(tmp_path):
    h=['采购计划id','值'];old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[h,['1','旧']]);book(new,[h,['1','新1']],[h,['2','新2']])
    target=write_merged_manifest(old,new,tmp_path/'plan.json',['采购计划id'],unique=True)
    assert [r['值'] for r in iter_rows(target,required=h,first=True)]==['新1','新2']


@pytest.mark.parametrize('field',['渠道订单编号','mtSku','采购计划id'])
def test_merge_keys_reject_numeric_long_identifier(tmp_path,field):
    old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[[field],[12345678901234567]])
    book(new,[[field],['12345678901234567']])
    with pytest.raises(ValueError,match='精度'):
        write_merged_manifest(old,new,tmp_path/'merged.json',[field],unique=True)


def test_timeliness_reads_all_merged_source_sheets(tmp_path):
    from app.timeliness import calculate_timeliness
    h=['渠道订单编号','mtSku','支付时间','采购渠道','支付状态','订单状态','发货时间','供应商名称']
    raw=['001','0002','2026-10-26 10:00:00','PDD','先款已支付','已发货','2026-10-26 11:00:00','甲']
    old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[h,raw]);raw2=list(raw);raw2[0]='003'
    book(new,[h,raw],[h,raw2])
    file=write_merged_manifest(old,new,tmp_path/'orders.json',['渠道订单编号','mtSku'])
    mapping=tmp_path/'mapping.xlsx';w=Workbook();w.active.title='供应商';w.active.append(['供应商名称','代号','负责人']);w.active.append(['甲','甲供应商','张']);w.save(mapping)
    r=calculate_timeliness(dict(business_date='2026-10-26',observation_date='2026-10-29',mapping_date='2026-10-29',orders_path=str(file),mapping_path=str(mapping)),tmp_path/'out',assessment_basis='legacy_daily')
    assert next(m for m in r['metrics'] if m['key']=='timeliness')['denominator']==2


@pytest.mark.parametrize('order',['001',''])
def test_new_blank_sku_kept_without_overwriting_old_valid_sku(tmp_path,order):
    h=['渠道订单编号','mtSku','支付状态','值'];old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[h,['001','sku','先款已支付','旧有效']])
    book(new,[h,[order,'','先款已支付','新空SKU']])
    target=write_merged_manifest(old,new,tmp_path/'orders.json',['渠道订单编号','mtSku'])
    rows=list(iter_rows(target,required=h))
    assert [r['值'] for r in rows]==['新空SKU','旧有效']
    assert rows[0]['mtSku']==''


def test_local_source_keeps_irrelevant_paid_web_blank_order_for_channel_filter(tmp_path):
    h=['渠道订单编号','mtSku','支付状态','采购渠道','值']
    old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    book(old,[h,['local-1','sku','未支付','XIANXIA','旧地采']])
    book(new,[h,['','sku','先款已支付','PDD','无编号网采'],['local-2','sku','未支付','XIANXIA','新地采']])
    target=write_merged_manifest(old,new,tmp_path/'local.json',['渠道订单编号','mtSku'],eligible_channels=['XIANXIA'])
    rows=list(iter_rows(target,required=h))
    assert [r['值'] for r in rows]==['无编号网采','新地采','旧地采']
    with pytest.raises(ValueError,match='空'):
        write_merged_manifest(old,new,tmp_path/'paid.json',['渠道订单编号','mtSku'],eligible_channels=['PDD','1688'])
