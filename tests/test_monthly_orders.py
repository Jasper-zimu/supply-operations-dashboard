import importlib,json
from pathlib import Path
from datetime import datetime,timezone
import pytest
from tests.test_shortage import book
from tests.test_monthly_order_source import HEADERS
from app.inputs import fingerprint
from app.monthly_order_batches import freeze_batch

def setup_batches(folder):
    folder.mkdir(parents=True,exist_ok=True)
    headers=HEADERS+['快递签收时间','一级申请原因','退款诉求','二级申请原因','揽收时间','门店收货时间','物流单号']
    def row(**kw):return [kw.get(h,'') for h in headers]
    payment=[row(**{'mtSku':'A','支付时间':'2026-10-01 10:00:00','采购渠道':'1688','支付状态':'先款已支付','订单状态':'已发货','发货时间':'2026-10-02 10:00:00','揽收时间':'2026-10-02 10:00:00','供应商名称':'甲店','渠道订单编号':'o1','订单商品实际补货数':'1','采购成本/元':'10','整单实付/元':'10'}),
             row(**{'mtSku':'B','支付时间':'2026-10-02 10:00:00','采购渠道':'PDD','支付状态':'先款已支付','订单状态':'下单待发货','供应商名称':'乙店','渠道订单编号':'o2','订单商品实际补货数':'2','采购成本/元':'5','整单实付/元':'10','退款单号':'r2','退款状态':'退款成功','退款金额/元':'2','退款时间':'2026-10-04 12:00:00','退款数量':'1'})]
    local=[row(**{'mtSku':'L','下单时间':'2026-10-03 10:00:00','采购渠道':'XIANXIA','订单状态':'未款已发货','供应商名称':'地采','渠道订单编号':'l1','订单商品实际补货数':'3','采购成本/元':'4'})]
    refunds=[row(**{'mtSku':'R','支付时间':'2026-09-30 10:00:00','采购渠道':'1688','支付状态':'先款已支付','订单状态':'已签收','供应商名称':'甲店','渠道订单编号':'r1','订单商品实际补货数':'4','采购成本/元':'5','快递签收时间':'2026-10-01 10:00:00','一级申请原因':'破损','退款单号':'rr1','退款状态':'退款成功','退款金额/元':'5','退款时间':'2026-10-03 12:00:00','退款数量':'1'}),
             row(**{'mtSku':'S','支付时间':'2026-09-10 10:00:00','采购渠道':'PDD','支付状态':'先款已支付','订单状态':'已签收','供应商名称':'乙店','渠道订单编号':'r3','订单商品实际补货数':'3','采购成本/元':'10','快递签收时间':'2026-09-11 10:00:00'})]
    result={}
    for role,rows,obs,start,end in [('payment',payment,'2026-11-07','20261001','20261031'),('local',local,'2026-11-07','20261001','20261031'),('refund',refunds,'2026-11-03','20260901','20261102')]:
        prefix='渠道下单时间' if role=='local' else '支付时间';records=[]
        for source,label in [('primateExcel',''),('procurementV2Excel','新')]:
            path=folder/(role+label+'.xlsx');book(path,{'订单':[headers]+rows})
            records.append({**fingerprint(path,'orders'),'key':f'env/prod/{source}/{obs[:4]+obs[5:7]}/{obs[-2:]}/order/export/file/{label}{prefix}订单详情{start}-{end}.xlsx','etag':'fixture','last_modified':int(datetime.fromisoformat(obs).replace(tzinfo=timezone.utc).timestamp())})
        result[role]=freeze_batch('2026-10',role,*records,folder/'batches',observation=obs,today='2026-11-07')
    cohort=folder/'cohort.json';cohort.write_text(json.dumps({'id':'seven','snapshot_date':'2026-11-07','cohort':[{'supplier_no':'XNS-1','supplier_name':'主体甲','owner':'月负责人'}],'aliases':{'甲店':'XNS-1','乙店':'XNS-1'}},ensure_ascii=False),encoding='utf-8')
    return result,cohort

def test_month_orders_reclassify_aliases_and_keep_separate_metric_denominators(tmp_path):
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src')
    r=m.calculate_month_orders('2026-10',b,c,tmp_path/'out',p0_skus=['A'],p0_version='p0-oct',today='2026-11-07')
    row=next(x for x in r['supplier_rows'] if not x['p0'])
    assert row['supplier_no']=='XNS-1' and row['owner']=='月负责人'
    assert row['timeliness']['numerator']=='1' and row['timeliness']['denominator']=='2' and row['timeliness']['rate']==.5
    assert row['procurement']['amount']=='18'
    assert row['refund']['numerator']=='5' and row['refund']['denominator']=='20' and row['refund']['rate']==.25
    assert row['late_sku_count']==1 and row['merchant_refund_sku_count']==1
    assert row['untimely_net_amount']=='8'
    assert r['late_amount_basis']['complete']
    assert not r['can_publish'] and not r['points_posted']
    assert len(r['daily_contributions']['refund'])==31

def test_missing_observation_source_never_becomes_zero_month_amount(tmp_path):
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src');del b['payment']
    r=m.calculate_month_orders('2026-10',b,c,tmp_path/'out',today='2026-11-07')
    assert not r['complete'] and r['missing_sources']==['payment']
    row=next(x for x in r['supplier_rows'] if not x['p0'])
    assert row['timeliness']['denominator'] is None and row['procurement']['amount'] is None
    assert row['refund']['numerator']=='5' and row['refund']['denominator']=='20'
    assert row['untimely_net_amount'] is None and row['late_sku_count'] is None

def test_cross_payment_date_conflict_blocks_affected_metrics_only(tmp_path):
    from openpyxl import load_workbook
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src')
    records=[]
    for record in b['payment']['sources']:
        path=Path(record['path']);wb=load_workbook(path);ws=wb.active;headers=[x.value for x in ws[1]]
        row=[x.value for x in ws[2]];row[headers.index('支付时间')]='2026-10-02 10:00:00';ws.append(row);wb.save(path);wb.close()
        records.append({**record,**fingerprint(path,'orders')})
    b['payment']=freeze_batch('2026-10','payment',*records,tmp_path/'new-batch',observation='2026-11-07',today='2026-11-07')
    r=m.calculate_month_orders('2026-10',b,c,tmp_path/'out',today='2026-11-07')
    assert not r['complete'] and not r['metrics_complete']
    row=next(x for x in r['supplier_rows'] if not x['p0'])
    assert row['timeliness']['rate'] is None and row['procurement']['amount'] is None
    assert row['refund']['rate']==.25
    assert r['metric_statuses']['timeliness']['complete'] is False and r['issues']

@pytest.mark.parametrize('paid',[True,False])
def test_invalid_paid_date_is_not_silently_dropped_but_unpaid_date_is_excluded(tmp_path,paid):
    from openpyxl import load_workbook
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src');records=[]
    for record in b['payment']['sources']:
        path=Path(record['path']);wb=load_workbook(path);ws=wb.active;headers=[x.value for x in ws[1]]
        ws.cell(2,headers.index('支付时间')+1,'not-a-date')
        if not paid:ws.cell(2,headers.index('支付状态')+1,'未支付')
        wb.save(path);wb.close();records.append({**record,**fingerprint(path,'orders')})
    b['payment']=freeze_batch('2026-10','payment',*records,tmp_path/'new-batch',observation='2026-11-07',today='2026-11-07')
    r=m.calculate_month_orders('2026-10',b,c,tmp_path/'out',today='2026-11-07')
    assert r['metrics_complete'] is (not paid)
    assert r['metric_statuses']['refund']['complete']
    if paid:
        row=next(x for x in r['supplier_rows'] if not x['p0'])
        assert row['procurement']['amount'] is None and row['timeliness']['rate'] is None
        assert r['issues']

def test_october_cohort_cannot_be_replaced_with_early_current_snapshot(tmp_path):
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src');payload=json.loads(c.read_text(encoding='utf-8'));payload['snapshot_date']='2026-11-02';c.write_text(json.dumps(payload),encoding='utf-8')
    with pytest.raises(ValueError,match='名单'):m.calculate_month_orders('2026-10',b,c,tmp_path/'out',today='2026-11-07')

def test_incomplete_late_amount_basis_does_not_allow_complete_candidate(tmp_path,monkeypatch):
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src')
    original=m.calculate_late_basis
    def missing(*args,**kwargs):
        r=original(*args,**kwargs);r['complete']=False;r['issues']=[{'issue':'未准时订单缺实付'}];r['by_supplier']['XNS-1']['amount']=None;return r
    monkeypatch.setattr(m,'calculate_late_basis',missing)
    r=m.calculate_month_orders('2026-10',b,c,tmp_path/'out',today='2026-11-07')
    assert r['metrics_complete'] and not r['fine_basis_complete'] and not r['complete'] and r['issues']

def test_completed_month_run_reuses_verified_result_without_any_daily_recalculation(tmp_path,monkeypatch):
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src');out=tmp_path/'out'
    first=m.calculate_month_orders('2026-10',b,c,out,today='2026-11-07')
    detail=out/'timeliness/2026-10-01/保存结果.json';before=detail.stat().st_mtime_ns
    def forbidden(*args,**kwargs):raise AssertionError('已完成日贡献不得重算')
    monkeypatch.setattr(m,'calculate_timeliness',forbidden);monkeypatch.setattr(m,'calculate_procurement',forbidden);monkeypatch.setattr(m,'calculate_refund',forbidden)
    (out/'月订单候选.json').unlink()  # 模拟原子状态已完成、辅助JSON尚未写出的中断。
    second=m.calculate_month_orders('2026-10',b,c,out,today='2026-11-07')
    assert second==first and detail.stat().st_mtime_ns==before and (out/'月订单候选.json').is_file()

def test_interrupted_month_only_calculates_unfinished_days_on_resume(tmp_path,monkeypatch):
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src');out=tmp_path/'out';original=m.calculate_timeliness;seen=[]
    def interrupted(a,*args,**kwargs):
        seen.append(a['business_date'])
        if len(seen)==3:raise RuntimeError('隔离模拟中断')
        return original(a,*args,**kwargs)
    monkeypatch.setattr(m,'calculate_timeliness',interrupted)
    with pytest.raises(RuntimeError,match='中断'):m.calculate_month_orders('2026-10',b,c,out,today='2026-11-07')
    resumed=[]
    def continue_daily(a,*args,**kwargs):resumed.append(a['business_date']);return original(a,*args,**kwargs)
    monkeypatch.setattr(m,'calculate_timeliness',continue_daily)
    result=m.calculate_month_orders('2026-10',b,c,out,today='2026-11-07')
    assert '2026-10-01' not in resumed and '2026-10-02' not in resumed and len(resumed)==29
    assert result['metrics_complete'] and result['supplier_rows'][0]['procurement']['amount']=='18'

def test_single_metric_month_does_not_recalculate_other_metrics(tmp_path,monkeypatch):
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src')
    def forbidden(*args,**kwargs):raise AssertionError('本次未选择的月指标不得重算')
    monkeypatch.setattr(m,'calculate_timeliness',forbidden);monkeypatch.setattr(m,'calculate_procurement',forbidden)
    r=m.calculate_month_orders('2026-10',b,c,tmp_path/'refund-only',metrics=['refund'],today='2026-11-07')
    assert r['complete'] and r['selected_metrics']==['refund'] and r['missing_sources']==[]
    row=next(v for v in r['supplier_rows'] if not v['p0']);assert row['refund']['rate']==.25 and row['timeliness']['rate'] is None and row['procurement']['amount'] is None

def test_payment_partition_is_shared_between_independent_metric_runs(tmp_path,monkeypatch):
    m=importlib.import_module('app.monthly_orders');source=importlib.import_module('app.monthly_order_source');b,c=setup_batches(tmp_path/'src');cache=tmp_path/'partitions'
    m.calculate_month_orders('2026-10',{'payment':b['payment']},c,tmp_path/'time',metrics=['timeliness'],partition_cache=cache,today='2026-11-07')
    original=source.iter_rows
    def cannot_read_payment_again(path,*args,**kwargs):
        if Path(path)==Path(b['payment']['manifest_path']):raise AssertionError('同一已校验支付分区不得再次扫描原订单')
        yield from original(path,*args,**kwargs)
    monkeypatch.setattr(source,'iter_rows',cannot_read_payment_again)
    r=m.calculate_month_orders('2026-10',{'payment':b['payment'],'local':b['local']},c,tmp_path/'purchase',metrics=['procurement'],partition_cache=cache,today='2026-11-07')
    assert r['supplier_rows'][0]['procurement']['amount']=='18' and r['complete']

def test_numeric_normalization_dependency_is_archived_and_invalidates_old_run(tmp_path,monkeypatch):
    import shutil
    m=importlib.import_module('app.monthly_orders');b,c=setup_batches(tmp_path/'src');fake=tmp_path/'code';fake.mkdir()
    for path in Path(m.__file__).parent.glob('*.py'):shutil.copy2(path,fake/path.name)
    monkeypatch.setattr(m,'__file__',str(fake/'monthly_orders.py'))
    r=m.calculate_month_orders('2026-10',{},c,tmp_path/'out',today='2026-11-07')
    assert 'presentation.py' in {Path(v['path']).name for v in r['engine_sources']}
    p=fake/'presentation.py';p.write_text(p.read_text(encoding='utf-8')+'\n# 隔离模拟规范化引擎版本变化\n',encoding='utf-8')
    with pytest.raises(ValueError,match='版本'):m.calculate_month_orders('2026-10',{},c,tmp_path/'out',today='2026-11-07')
