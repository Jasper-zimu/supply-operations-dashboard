from datetime import datetime,timezone
from pathlib import Path
import importlib
import pytest
from tests.test_monthly_order_source import source
from app.inputs import fingerprint

def records(tmp_path,observation='2026-11-07',start='20260901',end='20261031',role='payment'):
    old=source(tmp_path);new=tmp_path/'new.xlsx';new.write_bytes(old.read_bytes())
    prefix='支付时间' if role=='payment' else '渠道下单时间'
    directory=datetime.fromisoformat(observation).strftime('%Y%m/%d')
    result=[]
    for source_name,path,label in [('primateExcel',old,''),('procurementV2Excel',new,'新')]:
        result.append({**fingerprint(path,'orders'),'key':f'env/prod/{source_name}/{directory}/order/export/file/{label}{prefix}订单详情{start}-{end}.xlsx','etag':'frozen','last_modified':int(datetime.fromisoformat(observation).replace(tzinfo=timezone.utc).timestamp())})
    return result

def test_same_observation_matching_ranges_and_actual_file_hashes_are_frozen(tmp_path):
    m=importlib.import_module('app.monthly_order_batches');old,new=records(tmp_path)
    r=m.freeze_batch('2026-10','payment',old,new,tmp_path/'batches',observation='2026-11-07',today='2026-11-07')
    assert r['status']=='已锁定源批次' and not r['can_publish']
    assert r['business_start']=='2026-10-01' and r['business_end']=='2026-10-31'
    assert Path(r['manifest_path']).is_file()
    assert m.freeze_batch('2026-10','payment',old,new,tmp_path/'batches',observation='2026-11-07',today='2026-11-07')['id']==r['id']

def test_future_batch_or_missing_month_start_cannot_be_substituted(tmp_path):
    m=importlib.import_module('app.monthly_order_batches');old,new=records(tmp_path,start='20261004',end='20261106')
    with pytest.raises(ValueError,match='观察日'):m.freeze_batch('2026-10','payment',old,new,tmp_path/'batches',observation='2026-11-07',today='2026-11-02')
    with pytest.raises(ValueError,match='覆盖'):m.freeze_batch('2026-10','payment',old,new,tmp_path/'batches',observation='2026-11-07',today='2026-11-07')

def test_old_snapshot_and_new_snapshot_cannot_mix_observation_days(tmp_path):
    m=importlib.import_module('app.monthly_order_batches');old,new=records(tmp_path);new['key']=new['key'].replace('/202611/07/','/202611/10/')
    with pytest.raises(ValueError,match='观察日'):m.freeze_batch('2026-10','payment',old,new,tmp_path/'batches',observation='2026-11-07',today='2026-11-07')

def test_refund_month_keeps_shifted_payment_window_and_third_day_source(tmp_path):
    m=importlib.import_module('app.monthly_order_batches');old,new=records(tmp_path,observation='2026-11-03',start='20260901',end='20261102')
    r=m.freeze_batch('2026-10','refund',old,new,tmp_path/'batches',observation='2026-11-03',today='2026-11-03')
    assert (r['business_start'],r['business_end'])==('2026-09-01','2026-10-01')
    assert r['observation_date']=='2026-11-03'
