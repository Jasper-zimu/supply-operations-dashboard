from datetime import date, datetime
from decimal import Decimal
import json
import pytest
from app.score_monthly import assessment_period, metric_window, aggregate_month, ScoreMonthlyManager, public_results


def bundle(month='2026-11'):
    metrics={}
    for metric in ('shortage','timeliness','refund','procurement'):
        a,b=metric_window(month,metric);days=[]
        while a<=b:
            values={'shortage':dict(numerator='2',denominator='100'), 'timeliness':dict(numerator='99',denominator='100',late_net='12.30'), 'refund':dict(numerator='1',denominator='100'), 'procurement':dict(amount='1000')}[metric]
            days.append(dict(business_date=a.isoformat(),rows=[dict(supplier_no='S1',supplier='甲',identity='partner',**values)]))
            a=date.fromordinal(a.toordinal()+1)
        metrics[metric]=dict(complete=True,days=days,observation_date='2026-12-01',sources=[dict(sha256='a'*64)])
    return dict(metrics=metrics,feedback=[dict(supplier_no='S1',week_start='2026-11-16',score='0'),dict(supplier_no='S1',week_start='2026-11-23',score='1'),dict(supplier_no='S1',week_start='2026-11-30',score='2')],feedback_complete=True)


def test_windows():
    assert assessment_period('2026-11')==(date(2026,11,19),date(2026,11,30))
    assert metric_window('2026-11','refund')==(date(2026,10,20),date(2026,10,31))
    assert metric_window('2026-11','timeliness')==(date(2026,11,16),date(2026,11,27))
    assert metric_window('2026-11','shortage')==(date(2026,11,18),date(2026,11,29))
    assert assessment_period('2027-02')==(date(2027,2,1),date(2027,2,28))
    with pytest.raises(ValueError):assessment_period('2026-10')


def test_month_independent_sum_and_fines():
    row=aggregate_month('2026-11',bundle())['rows'][0]
    assert row['shortage_rate']=='0.02'
    assert row['procurement']=='12000'
    assert row['fines']==dict(shortage='30.00',timeliness='14.76',refund='1.20',feedback='3500.00',total='3545.96')


@pytest.mark.parametrize('n,expected',[('1','0.00'),('3','30.00'),('5','60.00'),('6','120.00')])
def test_shortage_tiers(n,expected):
    value=bundle()
    for day in value['metrics']['shortage']['days']:day['rows'][0]['numerator']=n
    assert aggregate_month('2026-11',value)['rows'][0]['fines']['shortage']==expected


def test_missing_day_and_money_never_zero():
    value=bundle();value['metrics']['shortage']['days'].pop()
    row=aggregate_month('2026-11',value)['rows'][0]
    assert row['shortage_rate'] is None and row['fines']['shortage'] is None
    value=bundle();value['metrics']['timeliness']['days'][0]['rows'][0]['late_net']=None
    assert aggregate_month('2026-11',value)['rows'][0]['fines']['timeliness'] is None


def test_no_daily_rate_averaging_and_exact_exemption():
    value=bundle()
    for i,day in enumerate(value['metrics']['shortage']['days']):
        day['rows'][0].update(numerator='1' if i==0 else '0',denominator='1' if i==0 else '1000',rate=.99)
    for day in value['metrics']['refund']['days']:day['rows'][0]['numerator']='0.5'
    for day in value['metrics']['timeliness']['days']:day['rows'][0]['numerator']='99.5'
    row=aggregate_month('2026-11',value)['rows'][0]
    assert row['fines']['shortage']=='0.00' and row['fines']['refund']=='0.00' and row['fines']['timeliness']=='0.00'


def test_versions_waiting_keeps_success_and_public_sanitized(tmp_path):
    value=bundle()
    class Source:
        def prepare(self,*args):return value
    manager=ScoreMonthlyManager(tmp_path,source_factory=lambda *args:Source(),clock=lambda:datetime(2026,12,1))
    first=manager.run('2026-11');assert first['status']=='complete'
    value['metrics']['refund']['complete']=False
    second=manager.run('2026-11');assert second['status']=='waiting'
    assert manager.latest('2026-11')['run_id']==first['run_id']
    assert manager.latest_status('2026-11')['run_id']==second['run_id']
    assert len(list((tmp_path/'supplier_score/monthly/2026-11').glob('*/result.json')))==2
    assert 'sources' not in json.dumps(public_results(tmp_path))
    assert not (tmp_path/'results.sqlite3').exists()


def test_not_mature_and_due_skip_success(tmp_path):
    calls=[]
    class Source:
        def prepare(self,*args):calls.append(1);return bundle()
    manager=ScoreMonthlyManager(tmp_path,source_factory=lambda *args:Source(),clock=lambda:datetime(2026,11,30))
    assert manager.run('2026-11')['status']=='not_mature' and not calls
    manager.clock=lambda:datetime(2026,12,1)
    assert len(manager.run_due())==1 and len(calls)==1
    assert manager.run_due()==[] and len(calls)==1


def test_reject_stale_observation_and_duplicate_days():
    value=bundle();value['metrics']['timeliness']['observation_date']='2026-11-30'
    assert aggregate_month('2026-11',value)['rows'][0]['fines']['timeliness'] is None
    value=bundle();value['metrics']['refund']['days'].append(value['metrics']['refund']['days'][0])
    assert aggregate_month('2026-11',value)['rows'][0]['fines']['refund'] is None


def test_default_missing_configuration_waits_without_touching_daily_db(tmp_path):
    manager=ScoreMonthlyManager(tmp_path,clock=lambda:datetime(2026,12,1))
    result=manager.run('2026-11')
    assert result['status']=='waiting' and result['rows']==[]
    assert not (tmp_path/'results.sqlite3').exists()


def test_same_observation_pair_full_custom_window():
    from app.score_monthly import select_fresh_pair
    observed=date(2026,12,1)
    stamp=datetime(2026,12,1,1).timestamp()
    def obj(kind,span):
        base='procurementV2Excel' if kind=='new' else 'primateExcel'
        prefix='新' if kind=='new' else ''
        return dict(key=f'env/prod/{base}/202612/01/order/export/file/{prefix}支付时间订单详情{span}.xlsx',last_modified=stamp)
    a,b=obj('old','20261116-20261129'),obj('new','20261116-20261129')
    assert select_fresh_pair([a,b],observed,'payment',date(2026,11,16),date(2026,11,29))==(a,b)
    with pytest.raises(FileNotFoundError):select_fresh_pair([a,obj('new','20261118-20261129')],observed,'payment',date(2026,11,16),date(2026,11,29))
    with pytest.raises(FileNotFoundError):select_fresh_pair([a,b],date(2026,12,2),'payment',date(2026,11,16),date(2026,11,29))


def test_complete_empty_business_is_exempt_without_fabricated_rate():
    value=bundle()
    for block in value['metrics'].values():
        for day in block['days']:day['rows']=[]
    value['suppliers']=[dict(supplier_no='S1',supplier='甲')]
    row=aggregate_month('2026-11',value)['rows'][0]
    assert row['shortage_rate'] is None and row['timely_rate'] is None and row['refund_rate'] is None
    assert row['fines']['shortage']=='0.00' and row['fines']['timeliness']=='0.00' and row['fines']['refund']=='0.00'


def test_corrupt_saved_result_is_rejected(tmp_path):
    class Source:
        def prepare(self,*args):return bundle()
    manager=ScoreMonthlyManager(tmp_path,source_factory=lambda *args:Source(),clock=lambda:datetime(2026,12,1))
    manager.run('2026-11');path=tmp_path/'supplier_score/monthly/2026-11/latest.json'
    saved=json.loads(path.read_text(encoding='utf-8'));saved['rows'][0]['procurement']='999999'
    path.write_text(json.dumps(saved),encoding='utf-8')
    with pytest.raises(ValueError):manager.latest('2026-11')


def test_default_shortage_uses_daily_merchant_union_and_distinct_supply(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from app.score_monthly import DefaultMonthlySource
    def r(sku,category='库存不足',no='S1',identity='partner'):
        return dict(supplier_no=no,supplier='甲',owner='乙',identity=identity,牵牛花sku=sku,二级分类=category)
    detail={}
    for role,rows in [('web_shortage',[r('x'),r('y','强凑过高'),r('p',no='',identity='pending')]),('batch_shortage',[r('x'),r('z','起批量不为1')]),('web_supply',[r('x'),r('x'),r('y')])]:
        path=tmp_path/(role+'.parquet');pq.write_table(pa.Table.from_pylist(rows),path);detail[role]=str(path)
    rows=DefaultMonthlySource._shortage_rows(dict(details=detail))
    known=next(r for r in rows if r['supplier_no']=='S1')
    assert known['numerator']=='1' and known['denominator']=='2'
    assert any(r['identity']=='pending' for r in rows)


def test_source_aliases_merge_before_late_basis():
    from app.score_monthly import merge_supplier_rows
    rows=merge_supplier_rows([dict(supplier_no='1',identity='partner',supplier='甲',owner='A',numerator=1,denominator=2),dict(supplier_no='1',identity='partner',supplier='乙',owner='B',numerator=2,denominator=3)],'timeliness')
    assert len(rows)==1 and rows[0]['numerator']=='3' and rows[0]['denominator']=='5' and rows[0]['owner']=='待匹配'


def test_default_real_order_engine_uses_pickup_and_full_paid_allocation(tmp_path):
    from tests.test_shortage import book
    from tests.test_monthly_order_source import HEADERS
    from app.monthly_order_source import partition_orders
    from app.score_monthly import DefaultMonthlySource
    headers=list(dict.fromkeys(HEADERS+['揽收时间','快递签收时间','一级申请原因']))
    def row(sku,cost,pickup,**extra):
        return {'mtSku':sku,'采购渠道':'1688','渠道订单编号':'o','支付时间':'2026-11-16 10:00:00','支付状态':'先款已支付','订单状态':'已发货','供应商名称':'甲店','订单商品实际补货数':'1','采购成本/元':cost,'整单实付/元':'100','发货时间':'2026-11-16 12:00:00','揽收时间':pickup,**extra}
    source=tmp_path/'payment.xlsx'
    records=[row('A','80','2026-11-19 12:00:00'),row('B','20','2026-11-17 12:00:00',**{'退款单号':'r1','退款状态':'退款成功','退款金额/元':'5','退款时间':'2026-11-20 00:00:00','退款数量':'1'})]
    book(source,{'订单':[headers]+[[r.get(h,'') for h in headers] for r in records]})
    partition=partition_orders(source,tmp_path/'partition.sqlite3','2026-11-16','2026-11-29','支付时间')
    mapping=tmp_path/'mapping.xlsx';book(mapping,{'供应商映射':[['供应商名称','代号','所属供应商编码','负责人','合作状态'],['甲店','甲','S1','乙','合作中']]})
    history=tmp_path/'history.json';history.write_text(json.dumps(dict(tables=dict(srm_supplier_history=[dict(supplier_no='S1',supplier_id=1,supplier_name='甲',responsible_person='乙',cooperation_status=2,deleted=0,version=1,valid_from='2026-01-01',valid_to=None)]))),encoding='utf-8')
    adapter=DefaultMonthlySource(tmp_path,tmp_path/'out',lambda:datetime(2026,12,1));block=dict(complete=True,days=[])
    adapter._orders('timeliness',(date(2026,11,16),date(2026,11,16)),dict(payment=partition),mapping,history,date(2026,12,1),block,lambda _:None)
    r=block['days'][0]['rows'][0]
    assert r['numerator']=='1' and r['denominator']=='2' and r['late_net']=='80'
    assert block['complete']


def test_all_month_owned_feedback_weeks_required_including_cross_month():
    from app.score_monthly import expected_week_starts
    assert expected_week_starts('2026-11')==['2026-11-16','2026-11-23','2026-11-30']
    assert expected_week_starts('2026-12')==['2026-12-07','2026-12-14','2026-12-21','2026-12-28']
    value=bundle();value['feedback'].pop()
    result=aggregate_month('2026-11',value);row=result['rows'][0]
    assert result['status']=='waiting' and row['fines']['feedback'] is None and row['fines']['total'] is None
    assert row['fines']['shortage']=='30.00'


def test_due_does_not_repeat_same_day_wait_but_retries_new_feedback(tmp_path):
    import sqlite3
    calls=[]
    class Source:
        def prepare(self,*args):calls.append(1);value=bundle();value['feedback'].pop();return value
    manager=ScoreMonthlyManager(tmp_path,source_factory=lambda *args:Source(),clock=lambda:datetime(2026,12,1))
    assert len(manager.run_due())==1
    assert manager.run_due()==[] and len(calls)==1
    with sqlite3.connect(tmp_path/'results.sqlite3') as connection:
        connection.execute('create table feedback_versions(id text,kind text,start text,end text,revision int,payload text)')
        connection.execute("insert into feedback_versions values('x','period','2026-11-30','2026-12-06',1,'{}')")
    assert len(manager.run_due())==1 and len(calls)==2
    manager.clock=lambda:datetime(2026,12,2)
    assert len(manager.run_due())==1 and len(calls)==3


def test_unmatched_supplier_keeps_month_waiting_instead_of_disappearing():
    value=bundle();value['metrics']['refund']['days'][0]['rows'].append(dict(supplier_no='',supplier='未匹配',identity='pending',numerator='1',denominator='10'))
    result=aggregate_month('2026-11',value)
    assert result['status']=='waiting' and result['issues'][0]['supplier']=='未匹配'


def test_feedback_before_activation_week_does_not_increase_month_fine():
    value=bundle()
    value['feedback'].extend([dict(supplier_no='S1',week_start='2026-11-02',score='0'),dict(supplier_no='S1',week_start='2026-11-09',score='0')])
    row=aggregate_month('2026-11',value)['rows'][0]
    assert row['fines']['feedback']=='3500.00'


def test_procurement_cannot_ignore_unassigned_local_business_dates(tmp_path):
    from tests.test_shortage import book
    from tests.test_monthly_order_source import HEADERS
    from app.monthly_order_source import partition_orders
    from app.score_monthly import DefaultMonthlySource
    adapter=DefaultMonthlySource(tmp_path,tmp_path/'out',lambda:datetime(2026,12,1))
    source=tmp_path/'orders.xlsx'
    record=dict(mtSku='A',采购渠道='XIANXIA',订单状态='下单待发货',供应商名称='甲店',订单商品实际补货数='1',下单时间='日期损坏',**{'采购成本/元':'10'})
    book(source,{'订单':[HEADERS]+[[record.get(h,'') for h in HEADERS]]})
    partitions={role:partition_orders(source,tmp_path/(role+'.sqlite3'),'2026-11-18','2026-11-29',field) for role,field in [('payment','支付时间'),('local','下单时间')]}
    mapping,history=monthly_mapping(tmp_path)
    block=dict(complete=True,days=[])
    with pytest.raises(ValueError,match='日期'):
        adapter._orders('procurement',(date(2026,11,18),date(2026,11,18)),partitions,mapping,history,date(2026,12,1),block,lambda _:None)


def test_oss_download_failure_is_recorded_as_waiting_version(tmp_path):
    import oss2
    class Source:
        def prepare(self,*args):raise oss2.exceptions.NoSuchKey(404,{},'',dict(Code='NoSuchKey',Message='原始来源尚未生成'))
    manager=ScoreMonthlyManager(tmp_path,source_factory=lambda *args:Source(),clock=lambda:datetime(2026,12,1))
    result=manager.run('2026-11')
    assert result['status']=='waiting' and 'NoSuchKey' in result['reason']
    assert manager.latest_status('2026-11')['run_id']==result['run_id']
    assert manager.latest('2026-11') is None


def monthly_mapping(tmp_path):
    from tests.test_shortage import book
    mapping=tmp_path/'mapping.xlsx'
    book(mapping,{'供应商映射':[['供应商名称','代号','所属供应商编码','负责人','合作状态'],['甲店','甲','S1','乙','合作中']]})
    history=tmp_path/'history.json'
    history.write_text(json.dumps(dict(tables=dict(srm_supplier_history=[dict(supplier_no='S1',supplier_id=1,supplier_name='甲',responsible_person='乙',cooperation_status=2,deleted=0,version=1,valid_from='2026-01-01',valid_to=None)]))),encoding='utf-8')
    return mapping,history


def test_monthly_mapping_reads_history_covering_old_refund_payment_days(tmp_path):
    from datetime import timedelta
    from app.score_monthly import DefaultMonthlySource
    from app.remote_sources import RemoteSources
    from app.shortage import load_mapping,apply_srm,match_key
    observed=[]
    versions=[dict(supplier_no='S1',supplier_id=1,supplier_name='甲',responsible_person='旧负责人',cooperation_status=2,deleted=0,version=1,valid_from='2026-01-01',valid_to='2026-10-25'),dict(supplier_no='S1',supplier_id=1,supplier_name='甲',responsible_person='新负责人',cooperation_status=2,deleted=0,version=2,valid_from='2026-10-25',valid_to=None)]
    def snapshot(day,folder):
        observed.append(day);folder.mkdir(parents=True,exist_ok=True)
        mapping,history=monthly_mapping(folder)
        selected=[r for r in versions if date.fromisoformat(r['valid_from'])<day+timedelta(days=1) and (not r['valid_to'] or date.fromisoformat(r['valid_to'])>day-timedelta(days=30))]
        history.write_text(json.dumps(dict(tables=dict(srm_supplier_history=selected))),encoding='utf-8')
        return mapping,history
    remote=RemoteSources({},tmp_path/'sources',bucket=object(),snapshot=snapshot)
    adapter=DefaultMonthlySource(tmp_path,tmp_path/'out',lambda:datetime(2026,12,1))
    mapping,history=adapter._monthly_mapping(remote,date(2026,12,1),date(2026,10,20),tmp_path/'relations')
    result=load_mapping(mapping,'2026-12-01');apply_srm(result,history,'2026-10-20')
    assert result['suppliers'][match_key('甲店')]['owner']=='旧负责人'
    assert result['suppliers'][match_key('甲店')]['identity']=='partner'
    assert min(observed)-timedelta(days=30)<=date(2026,10,20)


def test_default_prepare_runs_real_engines_from_fresh_dual_sources(tmp_path,monkeypatch):
    from datetime import timezone
    from tests.test_shortage import book
    from tests.test_monthly_order_source import HEADERS
    from app.inputs import fingerprint
    import app.remote_sources as sources
    from app.score_monthly import DefaultMonthlySource
    headers=list(dict.fromkeys(HEADERS+['揽收时间','快递签收时间','一级申请原因']))
    mapping,history=monthly_mapping(tmp_path)
    def order(sku,cost,paid_at='2026-11-18 10:00:00',**extra):
        row=dict(mtSku=sku,采购渠道='1688',渠道订单编号='o',支付时间=paid_at,支付状态='先款已支付',订单状态='已发货',供应商名称='甲店',订单商品实际补货数='1',下单时间='2026-11-18 09:00:00',发货时间='2026-11-18 11:00:00',揽收时间='2026-11-19 10:00:00',**{'采购成本/元':cost,'整单实付/元':'100'})
        return dict(row,**extra)
    payment=[order('A','80',**{'揽收时间':'2026-11-22 10:00:00'}),order('B','20',**{'揽收时间':'2026-11-22 10:00:00','退款单号':'r','退款状态':'退款成功','退款金额/元':'5','退款数量':'1','退款时间':'2026-11-21 10:00:00'})]
    # 退款源与支付源使用各自业务日期；旧源金额明显不同，验证按新源整组替换。
    refund=[order('C','10','2026-10-20 10:00:00',**{'快递签收时间':'2026-10-21 10:00:00','一级申请原因':'质量问题','退款单号':'rr','退款状态':'退款成功','退款金额/元':'1','退款数量':'1','退款时间':'2026-10-23 10:00:00'})]
    files={};objects=[]
    for role,span,rows in [('payment','20261118-20261118',payment),('refund','20261020-20261020',refund),('local','20261118-20261118',[])]:
        for kind in ('old','new'):
            name=('新' if kind=='new' else '')+('渠道下单时间' if role=='local' else '支付时间')+'订单详情'+span+'.xlsx'
            key='env/prod/'+('procurementV2Excel' if kind=='new' else 'primateExcel')+'/202612/01/order/export/file/'+name
            path=tmp_path/(role+'-'+kind+'.xlsx')
            content=rows if kind=='new' else [dict(r,**{'采购成本/元':'999'}) for r in rows]
            book(path,{'订单':[headers]+[[r.get(h,'') for h in headers] for r in content]})
            obj=dict(key=key,last_modified=datetime(2026,12,1,2,tzinfo=timezone.utc).timestamp(),etag='example',size=path.stat().st_size)
            objects.append(obj);files[key]=path
    inputs=dict(business_date='2026-11-18',snapshot_date='2026-11-19',supply_date='2026-11-18',mapping_date='2026-12-01',mapping_path=str(mapping),srm_history_path=str(history))
    tables={'plan':{'计划':[['牵牛花sku','供应商名称','供应来源','门店编码','计划状态说明'],['A','甲店','1688','门店1','库存不足'],['A','甲店','1688','门店2','起批量不为1']]},'master':{'主档':[['SKU编码','SKU商品标签'],['A',''],['B','']]},'supply':{'上线门店货源':[['牵牛花sku','供应商名称','采购spu','采购sku','供应来源'],['A','甲店','p1','s1','1688'],['A','甲店','p2','s2','1688'],['B','甲店','p3','s3','1688']]},'rules':{'关键词':[['关键词','一级分类','二级分类'],['库存不足','缺品','库存不足'],['起批量不为1','起批异常','起批量不为1']]}}
    for role,sheets in tables.items():
        path=tmp_path/(role+'.xlsx');book(path,sheets);inputs[role+'_path']=str(path)
    category_master=tmp_path/'category-master.xlsx'
    book(category_master,{'master-item':[['SKU编码','美团闪购渠道一级类目'],['A','乳品'],['B','常温食品']]})
    master_key='hej_master_item/202611/21/master.xlsx'
    objects.append(dict(key=master_key,last_modified=1,etag='test',size=category_master.stat().st_size))
    files[master_key]=category_master
    settings=tmp_path/'automation/settings.json';settings.parent.mkdir();settings.write_text(json.dumps(dict(rules_path=inputs['rules_path'],workbench_root=str(tmp_path/'workbench'))),encoding='utf-8')
    calls=[]
    class LocalRemote(sources.RemoteSources):
        def connect(self):calls.append(('connect',self.folder));self.bucket=object()
        def objects(self,prefix):return [r for r in objects if r['key'].startswith(prefix)]
        def acquire(self,obj,progress):
            path=files[obj['key']];return path,dict(obj,**fingerprint(path,'oss'))
        def mapping(self,day,folder):return mapping,history
        def prepare(self,day,metric,progress):calls.append((metric,day));return dict(inputs)
    monkeypatch.setattr(sources,'RemoteSources',LocalRemote)
    windows=dict(shortage=(date(2026,11,18),)*2,timeliness=(date(2026,11,18),)*2,procurement=(date(2026,11,18),)*2,refund=(date(2026,10,20),)*2)
    result=DefaultMonthlySource(tmp_path,tmp_path/'out',lambda:datetime(2026,12,1)).prepare('2026-11',windows,lambda _:None)
    assert all(v['complete'] for v in result['metrics'].values()),result['metrics']
    rows={key:value['days'][0]['rows'][0] for key,value in result['metrics'].items()}
    assert (rows['shortage']['numerator'],rows['shortage']['denominator'])==('1','2')
    assert (rows['timeliness']['numerator'],rows['timeliness']['denominator'],rows['timeliness']['late_net'])==('1','2','15')
    assert master_key in {source.get('key') for source in result['metrics']['timeliness']['sources']}
    assert rows['procurement']['amount']=='95'
    assert (rows['refund']['numerator'],rows['refund']['denominator'])==('1','10')
    assert calls[0]==('connect',tmp_path/'automation/sources')
    assert ('shortage','2026-11-19') in calls
    assert not (tmp_path/'results.sqlite3').exists()


def test_late_amount_cannot_allocate_without_order_skus_outside_partition(tmp_path):
    from tests.test_shortage import book
    from tests.test_monthly_order_source import HEADERS
    from app.monthly_order_source import partition_orders
    from app.score_monthly import DefaultMonthlySource
    headers=HEADERS+['揽收时间']
    def order(sku,paid_at,cost):
        return {'mtSku':sku,'采购渠道':'1688','渠道订单编号':'o','支付时间':paid_at,'支付状态':'先款已支付','订单状态':'已发货','供应商名称':'甲店','订单商品实际补货数':'1','采购成本/元':cost,'整单实付/元':'100','发货时间':'2026-11-18 11:00:00','揽收时间':'2026-11-22 10:00:00'}
    records=[order('A','2026-11-18 10:00:00','80'),order('B','2026-11-17 10:00:00','20')]
    source=tmp_path/'orders.xlsx';book(source,{'订单':[headers]+[[r.get(h,'') for h in headers] for r in records]})
    partition=partition_orders(source,tmp_path/'partition.sqlite3','2026-11-18','2026-11-18','支付时间')
    mapping,history=monthly_mapping(tmp_path)
    adapter=DefaultMonthlySource(tmp_path,tmp_path/'out',lambda:datetime(2026,12,1))
    category_master=tmp_path/'category-master.xlsx'
    book(category_master,{'master-item':[['SKU编码','美团闪购渠道一级类目'],['A','常温食品']]})
    with pytest.raises(ValueError,match='完整订单'):
        adapter._orders('timeliness',(date(2026,11,18),)*2,dict(payment=partition),mapping,history,date(2026,12,1),dict(complete=True,days=[],sources=[]),lambda _:None,category_master=lambda *_:(category_master,{'key':'master'}))
