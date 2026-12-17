"""十月独立月来源及候选编排；状态查询只读，来源到期后才执行，不自动核准。"""
from copy import deepcopy
from datetime import date,timedelta
from hashlib import sha256
import json
import multiprocessing
from pathlib import Path
import threading
from uuid import uuid4

from .automation import shanghai_clock
from .inputs import fingerprint
from .storage import encode,now
from .assessment_data import month_bounds
from .monthly_shortage import _take_lock,_release_lock
from .monthly_status import shortage_preparation

SCOPE='2026-10'
DEFINITIONS=(('cohort_primary','七日正式名单',7),('cohort_comparison','十日对照名单',10),
 ('refund_source','三日商责双源',3),('payment_primary','七日支付订单双源',7),('local_primary','七日下单订单双源',7),
 ('payment_comparison','十日支付订单双源',10),('local_comparison','十日下单订单双源',10),
 ('neutral','十月中立缺品事实',0),('shortage','独立月缺品归并',7),('orders_refund','独立月商责',7),
 ('orders_timeliness','独立月准时',7),('orders_procurement','独立月采购',7),
 ('orders_comparison','十日对照指标',10),('candidate','月候选汇合',7),('comparison','七日十日差异',10))

def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);temp=path.parent/(uuid4().hex[:16]+'.tmp')
    try:temp.write_text(encode(value),encoding='utf-8');temp.replace(path)
    finally:temp.unlink(missing_ok=True)

def combine_orders(results):
    """仅合并同一名单、同一版本的独立指标，不把缺来源填零。"""
    if not results:return None
    base=deepcopy(results[0]);rows={};statuses={m:dict(complete=False) for m in ('timeliness','procurement','refund')};sources={};engines=None;selected=set()
    for result in results:
        if result['month']!=base['month'] or result['version']!=base['version'] or result['cohort']['sha256']!=base['cohort']['sha256']:raise ValueError('月指标版本或冻结名单不同')
        if result.get('p0_version')!=base.get('p0_version'):raise ValueError('月指标P0版本不同')
        signature=sorted((Path(r['path']).name,r['sha256']) for r in result.get('engine_sources',[]))
        if engines is not None and signature!=engines:raise ValueError('月指标引擎不一致')
        engines=signature
        for m in result['selected_metrics']:
            if m in selected:raise ValueError('月指标重复，不能选择覆盖已有版本')
            selected.add(m);statuses[m]=result['metric_statuses'][m]
        for role,identity in result.get('source_batches',{}).items():
            if role in sources and sources[role]!=identity:raise ValueError('月指标混入不同观察批次')
            sources[role]=identity
        for row in result['supplier_rows']:
            key=(row['supplier_no'],bool(row.get('p0')))
            target=rows.setdefault(key,{**{k:v for k,v in row.items() if k not in ('timeliness','procurement','refund','late_sku_count','untimely_net_amount','merchant_refund_sku_count')},
                'timeliness':dict(numerator=None,denominator=None,rate=None),'refund':dict(numerator=None,denominator=None,rate=None),'procurement':dict(amount=None),
                'late_sku_count':None,'untimely_net_amount':None,'merchant_refund_sku_count':None})
            for m in result['selected_metrics']:target[m]=row[m]
            if 'timeliness' in result['selected_metrics']:
                target.update(late_sku_count=row.get('late_sku_count'),untimely_net_amount=row.get('untimely_net_amount'))
            if 'refund' in result['selected_metrics']:target['merchant_refund_sku_count']=row.get('merchant_refund_sku_count')
    timely=next((r for r in results if 'timeliness' in r['selected_metrics']),{})
    base.update(supplier_rows=list(rows.values()),selected_metrics=sorted(selected),metric_statuses=statuses,source_batches=sources,
        fine_basis_complete=timely.get('fine_basis_complete',False),complete=all(s['complete'] for s in statuses.values()) and timely.get('fine_basis_complete',False),
        metrics_complete=all(s['complete'] for s in statuses.values()),can_publish=False,points_posted=False)
    base['source_partitions']={k:v for r in results for k,v in r.get('source_partitions',{}).items()}
    for field in ('daily_contributions','overall'):
        base[field]={k:v for r in results for k,v in r.get(field,{}).items() if k in r['selected_metrics']}
    base['issues']=[v for r in results for v in r.get('issues',[])]
    base['late_amount_basis']=timely.get('late_amount_basis')
    base['certified_child_files']=[v for r in results for v in r.get('certified_child_files',[])]
    return base

class MonthlyWorkflow:
    def __init__(self,data_dir,automation,jobs,reports,*,backend=None,clock=None):
        self.data_dir=Path(data_dir);self.automation=automation;self.jobs=jobs;self.reports=reports;self.clock=clock or shanghai_clock
        self.backend=backend or WorkflowBackend(self);self.lock=threading.Lock();self.stop=threading.Event();self.worker=None;self.thread=None;self.child=None;self.checked=set()

    def folder(self,month):return self.data_dir/'monthly_workflow'/month
    def _load(self,month):
        path=self.folder(month)/'状态.json'
        if not path.exists():return {}
        value=json.loads(path.read_text(encoding='utf-8'))
        if value.get('month')!=month:raise ValueError('月流程状态月份不一致')
        return value.get('steps',{})

    def status(self,month):
        _,_,following=month_bounds(month);current=self.clock().date();out=[]
        try:steps=self._load(month)
        except (ValueError,OSError):steps={};out.append(dict(key='validation',label='执行条件',status='needs_review',message='月流程状态文件待核查，旧证据未覆盖',observation_date=None,updated_at=None))
        error_path=self.folder(month)/'错误.json'
        if error_path.exists():
            error=json.loads(error_path.read_text(encoding='utf-8'));out.append(dict(key='validation',label='执行条件',status='needs_review',observation_date=None,**error))
        for key,label,n in DEFINITIONS:
            due=following+timedelta(days=n-1) if n else date(2026,11,2)
            r=steps.get(key,{})
            state=r.get('status') or ('waiting_date' if current<due else 'waiting_source')
            if state=='running' and not self.lock.locked():state='waiting_source'
            out.append(dict(key=key,label=label,status=state,observation_date=due.isoformat() if n else None,
                message=r.get('message','未到约定观察日' if current<due else '等待准备来源'),updated_at=r.get('updated_at')))
        if month!=SCOPE:
            out=[dict(key='scope',label='执行范围',status='needs_review',message='当前统一规则仅授权十月；其他月份需另行确认',observation_date=None,updated_at=None)]
        return dict(month=month,busy=self.lock.locked(),enabled=bool(self.automation.config['enabled']) and month==SCOPE,steps=out,
            neutral=shortage_preparation(self.data_dir,month),comparison_available=steps.get('comparison',{}).get('status')=='completed',
            notice='仅准备独立月候选；不自动核准、确认应缴或入账积分。电脑关机不执行；错过名单观察日须补真实冻结来源。')

    def _verify(self,value):
        if isinstance(value,dict):
            if {'path','sha256','size'}<=value.keys():
                p=Path(value['path']);s=p.stat();key=(str(p),s.st_size,s.st_mtime_ns,value['sha256'])
                if key not in self.checked:
                    actual=fingerprint(p,'monthly_workflow')
                    if actual['sha256']!=value['sha256'] or actual['size']!=value['size']:raise ValueError('已认证月步骤文件发生变化，停止复用')
                    self.checked.add(key)
            for v in value.values():self._verify(v)
        elif isinstance(value,list):
            for v in value:self._verify(v)

    def _put(self,key,status,message,**extra):
        self.steps[key]=dict(status=status,message=message,updated_at=now(),**extra)
        atomic(self.folder(SCOPE)/'状态.json',dict(month=SCOPE,steps=self.steps))

    def _step(self,key,identity,call,*,cache=True):
        digest=sha256(encode(identity).encode()).hexdigest();old=self.steps.get(key,{})
        try:
            if cache and old.get('status')=='completed' and old.get('identity')==digest:
                self._verify(old['artifact']);value=json.loads(Path(old['artifact']['path']).read_text(encoding='utf-8'));self._verify(value);return value
            if self.stop.is_set():return None
            self._put(key,'running','准备及校验中')
            value=call()
            if value is None or value.get('waiting'):
                self._put(key,'waiting_source',(value or {}).get('message','等待完整来源'));return None
            if not cache:self._put(key,'completed','候选已重新汇合；等待业务复核' if key=='candidate' else '中立事实已齐，等待正式月度名单');return value
            target=self.folder(SCOPE)/'artifacts'/key/(digest+'.json')
            if target.exists():
                if target.read_text(encoding='utf-8')!=encode(value):raise ValueError('已认证步骤同名输出不同，停止覆盖')
            else:atomic(target,value)
            self._put(key,'completed','已保存并认证，输入未变时复用',identity=digest,artifact=fingerprint(target,'workflow_result'))
            return value
        except FileNotFoundError:
            self._put(key,'waiting_source','等待对应观察日完整双源或已锁定事实文件')
        except ValueError as exc:
            message=str(exc)
            if any(s in message.lower() for s in ('accesskey','secret','ltai','password')):message='本机凭据或认证数据待核查'
            self._put(key,'needs_review',message[:500])
        except Exception as exc:self._put(key,'failed',type(exc).__name__+'：来源或计算未完成，已认证步骤保留，可重试')
        return None

    def _daily_busy(self):
        if self.automation.status().get('busy'):return True
        if hasattr(self.jobs,'store'):
            with self.jobs.store.connect() as c:return bool(c.execute("SELECT EXISTS(SELECT 1 FROM jobs WHERE status IN ('queued','running'))").fetchone()[0])
        return any(r['status'] in ('queued','running') for r in self.jobs.list())

    def run_once(self,month):
        if month!=SCOPE:raise ValueError('仅执行已批准的十月独立月任务')
        if not self.automation.config['enabled']:return self.status(month)
        if not self.lock.acquire(blocking=False):return self.status(month)
        handle=None
        try:
            folder=self.folder(month);folder.mkdir(parents=True,exist_ok=True);handle=_take_lock(folder/'.month-workflow')
            self.steps=self._load(month);today=self.clock().date();_,_,following=month_bounds(month)
            due=lambda n:today>=following+timedelta(days=n-1)
            code=getattr(self.backend,'identity',lambda:'test-backend')()
            (self.folder(month)/'错误.json').unlink(missing_ok=True)
            cohorts={};batches={}
            for purpose,n in (('primary',7),('comparison',10)):
                if due(n):cohorts[purpose]=self._step('cohort_'+purpose,[month,purpose,code],lambda p=purpose:self.backend.cohort(month,p))
            for role,purpose,n,key in (('refund','primary',3,'refund_source'),('payment','primary',7,'payment_primary'),('local','primary',7,'local_primary'),('payment','comparison',10,'payment_comparison'),('local','comparison',10,'local_comparison')):
                if due(n):
                    observed=(following+timedelta(days=n-1)).isoformat()
                    batches[role,purpose]=self._step(key,[month,role,observed,code],lambda r=role,d=observed:self.backend.batch(month,r,d))
            if self._daily_busy():return self.status(month)
            self._step('neutral',[month,code],lambda:self.backend.neutral(month),cache=False)
            primary=cohorts.get('primary')
            if not primary or self.stop.is_set():return self.status(month)
            fact_identity=getattr(self.backend,'facts_identity',lambda m:shortage_preparation(self.data_dir,m))(month)
            short=self._step('shortage',[primary,fact_identity,code],lambda:self.backend.shortage(month,primary))
            computed=[]
            for metric,roles in (('refund',('refund',)),('timeliness',('payment',)),('procurement',('payment','local'))):
                source={role:batches.get((role,'primary')) for role in roles}
                if all(source.values()) and not self._daily_busy():
                    label='orders_'+metric
                    result=self._step(label,[primary,source,code],lambda src=source,m=metric,k=label:self.backend.orders(month,src,primary,[m],k))
                    if result:computed.append(result)
            orders=combine_orders(computed)
            if short or orders:self._step('candidate',[primary,short,orders],lambda:self.backend.candidate(month,primary,short,orders),cache=False)
            compared=None
            if due(10) and batches.get(('payment','comparison')) and batches.get(('local','comparison')) and batches.get(('refund','primary')):
                source={r:batches[r,'primary' if r=='refund' else 'comparison'] for r in ('payment','local','refund')}
                if not self._daily_busy():compared=self._step('orders_comparison',[primary,source,code],lambda:self.backend.orders(month,source,primary,['timeliness','procurement','refund'],'orders_comparison'))
            if orders and compared and cohorts.get('comparison') and not self._daily_busy():
                self._step('comparison',[orders,compared,cohorts,code],lambda:self.backend.comparison(month,orders,compared,cohorts))
            (self.folder(month)/'错误.json').unlink(missing_ok=True)
            return self.status(month)
        finally:
            if handle is not None:_release_lock(handle)
            self.lock.release()

    def trigger(self,month):
        if month!=SCOPE:raise ValueError('仅执行已批准的十月独立月任务')
        if not self.automation.config['enabled']:raise ValueError('请先启用自动更新')
        if self.worker and self.worker.is_alive():return self.status(month)
        def run():
            try:self.run_once(month)
            except Exception as exc:
                atomic(self.folder(month)/'错误.json',dict(message=type(exc).__name__+'：执行条件或锁定来源未齐备，请核查；原认证步骤保留',updated_at=now()))
        self.worker=threading.Thread(target=run,daemon=True,name='独立月来源准备');self.worker.start();return self.status(month)

    def start(self):
        def loop():
            import time
            last=0
            while not self.stop.wait(2):
                config=self.automation.config
                if config['enabled'] and self.clock().strftime('%H:%M')>=config['start_time'] and time.monotonic()-last>=config['retry_minutes']*60:
                    self.trigger(SCOPE);last=time.monotonic()
        self.thread=threading.Thread(target=loop,daemon=True,name='独立月来源检查');self.thread.start()

    def close(self):
        self.stop.set()
        if self.child and self.child.is_alive():self.child.terminate();self.child.join(5)
        if self.thread:self.thread.join(3)
        if self.worker:self.worker.join(3)

    def export(self,month,path):
        if not self.status(month)['comparison_available']:raise ValueError('七日十日差异尚未齐备')
        record=self._load(month)['comparison'];self._verify(record['artifact']);value=json.loads(Path(record['artifact']['path']).read_text(encoding='utf-8'));self._verify(value)
        from .monthly_comparison import export_comparison
        return export_comparison(value,path)

class WorkflowBackend:
    def __init__(self,workflow):self.owner=workflow
    def identity(self):
        # 每次调度锁定当前代码与P0；改代码另存运行，不采用旧输出。
        from .monthly_orders import ENGINE_NAMES
        files=sorted(set(ENGINE_NAMES)|{'monthly_workflow.py','monthly_worker.py','monthly_cohort.py','monthly_shortage.py','monthly_comparison.py','remote_sources.py'})
        package=self.owner.data_dir/'monthly_preparation'/SCOPE/'inputs/十月独立月来源包.json'
        return [*[fingerprint(Path(__file__).with_name(n),'code')['sha256'] for n in files],fingerprint(package,'package')['sha256'] if package.exists() else None]
    def cohort(self,month,purpose):
        from .monthly_cohort import acquire_cohort
        path=self.owner.folder(month)/'cohorts'/(purpose+'.json')
        record=acquire_cohort(month,purpose,self.owner.automation.config,path)
        return {**fingerprint(path,'monthly_cohort'),'id':record['id'],'source':record['source']}
    def batch(self,month,role,observation):
        from .monthly_order_batches import select_batch_objects,freeze_batch
        from .remote_sources import RemoteSources
        from .monthly_orders import _validate_batch
        folder=self.owner.folder(month)/'batches';pointer=folder/(role+'_'+observation+'.json')
        if pointer.exists():
            saved=json.loads(pointer.read_text(encoding='utf-8'));_validate_batch(saved,month,role,self.owner.clock().date());return saved
        remote=RemoteSources(self.owner.automation.config,self.owner.data_dir/'automation');remote.connect();observed=date.fromisoformat(observation);objects=[]
        for source in ('primateExcel','procurementV2Excel'):objects.extend(remote.objects(f'env/prod/{source}/{observed:%Y%m}/{observed:%d}/order/export/file/'))
        pair=select_batch_objects(objects,month,role,observation);records=[]
        for obj in pair:
            _,receipt=remote.acquire(obj,lambda message:None);records.append(receipt)
        saved=freeze_batch(month,role,*records,folder,observation=observation)
        atomic(pointer,saved);return saved
    def _compute(self,task):
        from .monthly_worker import worker_entry
        folder=self.owner.folder(task['month'])/'workers';folder.mkdir(parents=True,exist_ok=True);output=folder/(uuid4().hex+'.json')
        task={**task,'data_dir':str(self.owner.data_dir),'daily_db_path':str(self.owner.jobs.store.path) if hasattr(self.owner.jobs,'store') else None}
        self.owner.child=multiprocessing.get_context('spawn').Process(target=worker_entry,args=(task,str(output)))
        self.owner.child.start()
        while self.owner.child.is_alive():
            self.owner.child.join(.5)
            if self.owner.stop.is_set():
                self.owner.child.terminate();self.owner.child.join(5);raise RuntimeError('月计算已中断，已认证步骤可恢复')
        if not output.exists():raise RuntimeError('月计算进程未留下认证回执')
        receipt=json.loads(output.read_text(encoding='utf-8'))
        if not receipt['ok']:raise ValueError(receipt['error'])
        return receipt['result']
    def neutral(self,month):
        self.locked_p0(month)
        self.facts_identity(month)
        progress=shortage_preparation(self.owner.data_dir,month)
        if progress['completed_days']==progress['expected_days']:return dict(completed_days=progress['completed_days'])
        package=json.loads((self.owner.data_dir/'monthly_preparation'/month/'inputs/十月独立月来源包.json').read_text(encoding='utf-8'))
        current=self.owner.data_dir/'monthly_preparation'/month/'shortage_progress.json';saved=json.loads(current.read_text(encoding='utf-8')) if current.exists() else {}
        for item in package['days']:
            if item['business_date'] in saved.get('completed_days',{}):continue
            if self.owner.stop.is_set() or self.owner._daily_busy():return dict(waiting=True,message='日任务优先，月事实等待继续')
            result=self._compute(dict(kind='neutral',month=month,day=item['business_date']))
            if result.get('waiting'):return result
        return dict(completed_days=31)
    def shortage(self,month,cohort):
        progress=self.owner.data_dir/'monthly_preparation'/month/'shortage_progress.json'
        saved=json.loads(progress.read_text(encoding='utf-8')) if progress.exists() else {}
        if len(saved.get('completed_days',{}))!=31:return dict(waiting=True,message='等待31天全部中立事实齐备')
        result=self._compute(dict(kind='shortage',month=month,fact_paths=[r['path'] for r in saved['completed_days'].values()],cohort_path=cohort['path']))
        result['fact_certificates']=self.facts_identity(month)['facts']
        return result
    def facts_identity(self,month):
        path=self.owner.data_dir/'monthly_preparation'/month/'shortage_progress.json'
        saved=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        package=self.owner.data_dir/'monthly_preparation'/month/'inputs/十月独立月来源包.json'
        if saved and (saved.get('package_sha256')!=fingerprint(package,'package')['sha256'] or saved.get('engine_sha256')!=fingerprint(Path(__file__).with_name('monthly_shortage.py'),'engine')['sha256']):
            raise ValueError('中立事实进度与当前锁定来源包或事实引擎不一致，须核对后另存版本')
        return dict(package=saved.get('package_sha256'),engine=saved.get('engine_sha256'),
            facts=[fingerprint(r['path'],'neutral_fact') for _,r in sorted(saved.get('completed_days',{}).items())])
    def orders(self,month,batches,cohort,metrics,label):
        p0=self.locked_p0(month);version=p0['id']
        identity=sha256(encode([batches,cohort,metrics,self.identity(),p0]).encode()).hexdigest()
        return self._compute(dict(kind='orders',month=month,batches=batches,cohort_path=cohort['path'],metrics=metrics,p0_skus=p0['skus'],p0_version=version,
            output_dir=str(self.owner.folder(month)/'calculations'/label/identity),partition_cache=str(self.owner.folder(month)/'partitions')))
    def locked_p0(self,month):
        package=json.loads((self.owner.data_dir/'monthly_preparation'/month/'inputs/十月独立月来源包.json').read_text(encoding='utf-8'));days=package.get('days',[])
        if package.get('month')!=month or package.get('confirmed_plan_days')!=31 or not package.get('rules_locked') or len(days)!=31 or {d.get('business_date') for d in days}!={f'2026-10-{i:02}' for i in range(1,32)}:
            raise ValueError('十月锁定来源包未齐备或月份不一致')
        versions={d.get('p0_version') for d in days}
        if len(versions)!=1 or not next(iter(versions)):raise ValueError('锁定来源包P0版本不一致')
        p0=self.owner.reports.store.get_p0(next(iter(versions)))
        if not p0 or p0['month']!=month or not p0['skus'] or any(d.get('p0_source_hash')!=p0['source_hash'] for d in days):raise ValueError('锁定来源包P0月份或来源摘要不一致')
        return p0
    def candidate(self,month,cohort,shortage,orders):return self.owner.reports.prepare(month,cohort['path'],shortage=shortage,orders=orders)
    def comparison(self,month,primary,comparison,cohorts):
        identity=sha256(encode([primary,comparison,cohorts,self.identity()]).encode()).hexdigest()
        return self._compute(dict(kind='comparison',month=month,primary=primary,comparison=comparison,cohorts=cohorts,
            output_dir=str(self.owner.folder(month)/'comparisons'/identity)))

def build_comparison(task,progress=None):
        from .monthly_comparison import compare_month_orders,compare_order_partitions
        from .assessment_rules import VERSION
        from .monthly_cohort import read_cohort
        primary=deepcopy(task['primary']);comparison=deepcopy(task['comparison']);_,_,following=month_bounds(task['month'])
        for r,n in ((primary,7),(comparison,10)):r.update(observation_date=(following+timedelta(days=n-1)).isoformat(),rule_version=VERSION)
        a=read_cohort(task['cohorts']['primary']['path']);b=read_cohort(task['cohorts']['comparison']['path'])
        result=compare_month_orders(primary,comparison,primary_cohort=a,comparison_cohort=b);paths={}
        folder=Path(task['output_dir']);folder.mkdir(parents=True,exist_ok=True)
        allowed={r['supplier_no'] for r in a['cohort']};aliases={k:v for k,v in a['aliases'].items() if v in allowed}
        for role in ('payment','local'):
            target=folder/(role+'.jsonl')
            part=compare_order_partitions(primary['source_partitions'][role]['path'],comparison['source_partitions'][role]['path'],aliases,output_path=target,progress=progress)
            part['evidence']=fingerprint(target,'order_difference');paths[role]=part
        merged=folder/'全部订单差异.jsonl';temp=folder/(uuid4().hex[:12]+'.tmp');count=0
        try:
            with temp.open('w',encoding='utf-8') as out:
                for role,part in paths.items():
                    with Path(part['order_diff_jsonl']).open(encoding='utf-8') as stream:
                        for line in stream:
                            out.write(encode({**json.loads(line),'role':role})+'\n');count+=1
            if merged.exists():
                if fingerprint(merged,'old')['sha256']!=fingerprint(temp,'new')['sha256']:raise ValueError('已认证订单差异发生变化，拒绝覆盖')
            else:temp.replace(merged)
        finally:temp.unlink(missing_ok=True)
        result.update(order_sku_differences=[],order_diff_jsonl=str(merged),order_diff_count=count,order_diff_evidence=fingerprint(merged,'order_difference'),
            order_diff_complete=all(p['order_diff_complete'] for p in paths.values()),order_partition_comparisons=paths)
        return result
