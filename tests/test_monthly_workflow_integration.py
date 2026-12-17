"""隔离集成验收：不连接OSS/SRM、不读取正式数据目录。

SRM七/十日快照、双源订单和31日缺品Excel均为合成fixture。
freeze_cohort/freeze_batch、缺品准备及归并、月订单计算、差异组装、候选汇合
使用真实实现；只以同步计算和today参数模拟2026-11-10，避免真实日期及进程依赖。
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from openpyxl import load_workbook
import pytest

from app.inputs import fingerprint
from app.storage import encode
from app.monthly_cohort import freeze_cohort, read_cohort
from app.monthly_order_batches import freeze_batch
from app.monthly_orders import calculate_month_orders
from app.monthly_shortage import prepare_day, summarize_month
from app.monthly_workflow import MonthlyWorkflow, WorkflowBackend, build_comparison
from app.monthly_worker import _order_certificates
from tests.test_monthly_orders import setup_batches
from tests.test_monthly_shortage import inputs
from tests.test_monthly_reports import fixture as reports_fixture

MONTH = '2026-10'
TODAY = '2026-11-10'


def _cohort(folder, purpose):
    day = '2026-11-07' if purpose == 'primary' else TODAY
    changed = purpose == 'comparison'
    raw = dict(read_only=True, captured_start=day+'T09:00:00+08:00', captured_end=day+'T09:00:01+08:00',
        suppliers=[dict(supplier_id=1,supplier_no='XNS-1',supplier_name='主体甲',responsible_person='十日新负责人' if changed else '七日负责人',cooperation_status=2,deleted=0),
                   dict(supplier_id=2,supplier_no='XNS-2',supplier_name='主体乙',responsible_person='乙负责人',cooperation_status=2 if changed else 4,deleted=0)],
        points=[dict(supply_point_name='甲店',supplier_id=1,status=2,deleted=0),
                dict(supply_point_name='乙店',supplier_id=2 if changed else 1,status=2,deleted=0)],
        history=[dict(supplier_id=1,supplier_no='XNS-1',supplier_name='历史甲'),dict(supplier_id=2,supplier_no='XNS-2',supplier_name='历史乙')])
    path=folder/(purpose+'.json')
    record=freeze_cohort(MONTH,raw,path,purpose=purpose,today=TODAY)
    assert read_cohort(path)==record
    return {**fingerprint(path,'monthly_cohort'),'id':record['id'],'source':record['source']}


def _batches(folder):
    original,_ = setup_batches(folder/'sources')
    primary={};comparison={}
    sku_map={'A':'1','B':'2','L':'3','R':'4','S':'5'}
    for role,batch in original.items():
        receipts=[]
        for record in batch['sources']:
            path=Path(record['path']);wb=load_workbook(path);ws=wb.active
            column=[c.value for c in ws[1]].index('mtSku')+1
            for row in range(2,ws.max_row+1):
                ws.cell(row,column,sku_map[ws.cell(row,column).value])
            wb.save(path);wb.close()
            receipts.append({**record,**fingerprint(path,'orders')})
        primary[role]=freeze_batch(MONTH,role,*receipts,folder/'seven',observation=batch['observation_date'],today=TODAY)
        if role=='refund':
            comparison[role]=primary[role]
            continue
        tenth=[]
        for index,record in enumerate(receipts):
            source=Path(record['path']);path=folder/(f'ten_{role}_{index}.xlsx')
            wb=load_workbook(source);ws=wb.active;headers=[c.value for c in ws[1]]
            if role=='payment':
                # 十日来源补全实际揽收；只有发货状态不足以改变月考核准时判定。
                ws.cell(3,headers.index('订单状态')+1,'已发货')
                ws.cell(3,headers.index('发货时间')+1,'2026-10-03 10:00:00')
                ws.cell(3,headers.index('揽收时间')+1,'2026-10-03 10:00:00')
            wb.save(path);wb.close()
            tenth.append({**record,**fingerprint(path,'orders'),
                'key':record['key'].replace('/07/','/10/'),
                'last_modified':int(datetime(2026,11,10,tzinfo=timezone.utc).timestamp())})
        comparison[role]=freeze_batch(MONTH,role,*tenth,folder/'ten',observation=TODAY,today=TODAY)
    return primary,comparison


class IsolatedBackend(WorkflowBackend):
    """来源获取替换为已冻结fixture，其余编排、计算、候选及导出均为真实实现。"""
    def __init__(self,owner,cohorts,batches,facts,p0):
        super().__init__(owner);self.cohorts=cohorts;self.batches=batches;self.facts=facts;self.p0=p0;self.computations=[]
    def identity(self):return '隔离集成固定代码身份'
    def cohort(self,month,purpose):return self.cohorts[purpose]
    def batch(self,month,role,observation):
        return self.batches[0 if observation!='2026-11-10' else 1][role]
    def neutral(self,month):return {'completed_days':31,'fixture_notice':'31日合成缺品来源，已用真实引擎准备'}
    def facts_identity(self,month):return {'facts':[fingerprint(p,'neutral_fact') for p in self.facts]}
    def shortage(self,month,cohort):
        self.computations.append(('shortage',cohort['path']))
        result=summarize_month(month,self.facts,cohort['path'],today=TODAY)
        result['fact_certificates']=self.facts_identity(month)['facts']
        return result
    def locked_p0(self,month):return self.p0
    def _compute(self,task):
        self.computations.append((task['kind'],task.get('cohort_path')))
        if task['kind']=='comparison':return build_comparison(task)
        assert task['kind']=='orders'
        # pytest临时根目录较长；测试输出缩短，避免Windows SQLite路径上限干扰业务验收。
        task={**task,'output_dir':str(self.owner.data_dir/'c'/sha256(encode(task).encode()).hexdigest()[:20]),
              'partition_cache':str(self.owner.data_dir/'p')}
        result=calculate_month_orders(task['month'],task['batches'],task['cohort_path'],task['output_dir'],
            p0_skus=task['p0_skus'],p0_version=task['p0_version'],metrics=task['metrics'],
            partition_cache=task['partition_cache'],today=TODAY)
        return {**result,'certified_child_files':_order_certificates(task['output_dir'])}


@pytest.fixture
def integrated(tmp_path):
    reports,store,*_=reports_fixture(tmp_path)
    reports.today=TODAY
    p0_id=store.save_p0(MONTH,['1'],'isolated-p0-source')
    cohorts={purpose:_cohort(tmp_path/'cohorts',purpose) for purpose in ('primary','comparison')}
    batches=_batches(tmp_path/'orders')
    source=inputs(tmp_path/'shortage-inputs',plan=[['1','甲店','1688','店1','库存不足']],
                  supply=[['1','甲店','p','s','1688','店1'],['2','乙店','p','t','1688','店1']])
    facts=[]
    for day in range(1,32):
        business=f'2026-10-{day:02}';following='2026-11-01' if day==31 else f'2026-10-{day+1:02}'
        target=tmp_path/'facts'/(business+'.sqlite3')
        prepare_day({**source,'business_date':business,'snapshot_date':following,'p0_version':p0_id},target,p0_skus=['1'])
        facts.append(str(target))
    automation=SimpleNamespace(config={'enabled':True,'start_time':'08:30','retry_minutes':15},status=lambda:{'busy':False})
    jobs=SimpleNamespace(list=lambda:[])
    workflow=MonthlyWorkflow(tmp_path/'workflow-data',automation,jobs,reports,clock=lambda:datetime.fromisoformat(TODAY+'T10:00:00+08:00'))
    workflow.backend=IsolatedBackend(workflow,cohorts,batches,facts,store.get_p0(p0_id))
    return workflow,reports,store


def _artifact(workflow,key):
    step=workflow._load(MONTH)[key]
    assert step['status']=='completed',step
    return json.loads(Path(step['artifact']['path']).read_text(encoding='utf-8'))


def test_isolated_month_pipeline_preserves_daily_evidence_and_only_prepares_candidates(integrated,tmp_path,monkeypatch):
    workflow,reports,store=integrated
    status=workflow.run_once(MONTH)
    assert status['comparison_available'],status
    parts=[_artifact(workflow,'orders_'+metric) for metric in ('refund','timeliness','procurement')]
    for result,metric in zip(parts,('refund','timeliness','procurement')):
        assert result['selected_metrics']==[metric] and result['complete']
        expected_days=({f'2026-09-{day:02}' for day in range(1,31)}|{'2026-10-01'}) if metric=='refund' else {f'2026-10-{day:02}' for day in range(1,32)}
        assert {row['business_date'] for row in result['daily_contributions'][metric]}==expected_days
        assert result['certified_child_files']
    candidates=reports.versions(MONTH);assert len(candidates)==1
    candidate=candidates[0];combined=candidate['data']['source_inputs']['orders']
    assert set(combined['selected_metrics'])=={'refund','timeliness','procurement'}
    assert all(len(combined['daily_contributions'][metric])==31 for metric in ('refund','timeliness','procurement'))
    assert combined['p0_version']==workflow.backend.p0['id']
    assert combined['fine_basis_complete'] and combined['late_amount_basis']['complete']
    ordinary=next(row for row in combined['supplier_rows'] if not row['p0'])
    p0=next(row for row in combined['supplier_rows'] if row['p0'])
    assert ordinary['timeliness']['rate']==.5 and ordinary['procurement']['amount']=='18'
    assert ordinary['refund']['rate']==.1 and ordinary['untimely_net_amount']=='8'
    assert p0['timeliness']['rate']==1 and p0['untimely_net_amount']=='0'
    assert candidate['data']['source_inputs']['shortage']['complete']
    comparison=_artifact(workflow,'comparison')
    assert comparison['primary']['cohort']['sha256']==comparison['comparison']['cohort']['sha256']==workflow.backend.cohorts['primary']['sha256']
    assert {row['supplier_no'] for row in comparison['comparison']['supplier_rows']}=={'XNS-1'}
    impact=comparison['cohort_impact']
    assert impact['complete'] and not impact['affects_order_comparison']
    assert [row['supplier_no'] for row in impact['added']]==['XNS-2']
    assert any(row['alias']=='乙店' and row['comparison']=='XNS-2' for row in impact['alias_changes'])
    assert all(row['owner']=='七日负责人' for row in comparison['comparison']['supplier_rows'])
    assert not comparison['can_publish'] and not comparison['points_posted'] and not comparison['comparison_is_truth']
    timely_fines=comparison['penalty_changes'][0]['timeliness']
    assert timely_fines['band_changed'] and timely_fines['primary_amount']=='0.80' and timely_fines['comparison_amount']=='0.00'
    assert comparison['order_diff_count']>=1
    differences=[json.loads(line) for line in Path(comparison['order_diff_jsonl']).read_text(encoding='utf-8').splitlines()]
    assert any(row['role']=='payment' and row['order_no']=='o2' and row['sku']=='2' for row in differences)
    export=workflow.export(MONTH,tmp_path/'隔离七十日差异.xlsx')
    wb=load_workbook(export,read_only=True,data_only=True)
    try:
        rows=list(wb['订单SKU差异'].values)
        assert any(row[1]=='o2' and row[2]=='2' and row[9]=='支付' for row in rows[1:])
        assert '名单影响' in wb.sheetnames and len(list(wb['名单影响'].values))>1
    finally:wb.close()
    before_calls=list(workflow.backend.computations)
    def forbidden(*args,**kwargs):raise AssertionError('已认证月指标不得重算')
    monkeypatch.setattr('app.monthly_orders.calculate_timeliness',forbidden)
    monkeypatch.setattr('app.monthly_orders.calculate_procurement',forbidden)
    monkeypatch.setattr('app.monthly_orders.calculate_refund',forbidden)
    workflow.run_once(MONTH)
    assert workflow.backend.computations==before_calls
    restored=MonthlyWorkflow(workflow.data_dir,workflow.automation,workflow.jobs,reports,clock=workflow.clock)
    old=workflow.backend
    restored.backend=IsolatedBackend(restored,old.cohorts,old.batches,old.facts,old.p0)
    assert restored.run_once(MONTH)['comparison_available']
    assert restored.backend.computations==[]
    assert [record['id'] for record in reports.versions(MONTH)]==[candidate['id']]
    summary=reports.summary(MONTH)
    assert not summary['reports'] and summary['no_automatic_points'] and summary['no_automatic_receivables']
    assert all(not row['complete'] for row in candidate['data']['supplier_rows'])
    with store.connect() as c:
        for table in ('results','assessment_reports','assessment_ledger','assessment_month_approvals'):
            assert c.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]==0
    before=workflow._load(MONTH)
    assert workflow.status('2026-09')['enabled'] is False
    with pytest.raises(ValueError,match='十月'):workflow.run_once('2026-09')
    assert workflow._load(MONTH)==before
