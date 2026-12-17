"""独立月履约罚款重算；原始来源与日报库只读，版本输出不回写财务。"""
from collections import defaultdict
from calendar import monthrange
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import threading
from uuid import uuid4

from .automation import shanghai_clock
from .storage import encode
from .shortage_revocations import in_window, read_shortage_revocations, revocation_version, revoked_shortage

LEGACY_SHORTAGE_VERSION='score-monthly-20261118.1'
VERSION='score-monthly-20261119.1'
START=date(2026,11,19)
DELAYS={'shortage':1,'procurement':1,'timeliness':3,'refund':30}


def assessment_period(month):
    first=date.fromisoformat(str(month)+'-01')
    if first.strftime('%Y-%m')!=month or first<START.replace(day=1):raise ValueError('考核月份须从2026-11开始')
    return max(first,START),first.replace(day=monthrange(first.year,first.month)[1])


def metric_window(month,metric):
    if metric not in DELAYS:raise ValueError('未知月指标')
    a,b=assessment_period(month);delta=timedelta(days=DELAYS[metric])
    return a-delta,b-delta


def expected_week_starts(month):
    first,last=assessment_period(month)
    monday=first-timedelta(days=first.weekday())
    return [d.isoformat() for d in _days(monday,last) if d.weekday()==0 and d.strftime('%Y-%m')==month]


def _days(a,b):
    while a<=b:
        yield a
        a+=timedelta(days=1)


def _number(value):
    if value is None or isinstance(value,bool):return None
    try:
        n=Decimal(str(value))
        return n if n.is_finite() and n>=0 else None
    except (InvalidOperation,ValueError):return None


def _money(n):return None if n is None else str(n.quantize(Decimal('.01'),rounding=ROUND_HALF_UP))


def _window_json(month,metric):
    a,b=metric_window(month,metric);return dict(start=a.isoformat(),end=b.isoformat())


def _month_revocations(data_dir, month):
    first,last=metric_window(month,'shortage')
    return in_window(read_shortage_revocations(data_dir),first.isoformat(),last.isoformat())


def aggregate_month(month,bundle):
    """source.prepare协议：metrics[指标]={complete,days:[{business_date,rows}],sources,observation_date}。

    每天必须有记录（无业务使用空rows）；rows使用合作supplier_no，分子分母为原始计数/金额。
    timeliness行另有late_net（全单实付分摊扣成功退款）；procurement行使用amount。
    任何缺日、重复日、缺源或金额冲突都保留None；绝不读取行内日报率。
    """
    period=assessment_period(month);registry={};collected={};statuses={};issues=[]
    for metric in DELAYS:
        block=bundle.get('metrics',{}).get(metric,{})
        expected={d.isoformat() for d in _days(*metric_window(month,metric))}
        days=block.get('days',[]);actual=[d.get('business_date') for d in days]
        reasons=[]
        if block.get('complete') is not True:reasons.append(block.get('reason') or '原始来源未完整')
        if set(actual)!=expected or len(actual)!=len(expected):reasons.append('业务日期缺失、重复或超出窗口')
        if not block.get('sources') or any(not r.get('sha256') for r in block.get('sources',[])):reasons.append('缺少源指纹')
        try:
            observed=date.fromisoformat(block.get('observation_date',''))
            if observed<=period[1]:reasons.append('未使用月结束后的新观察批次')
        except ValueError:reasons.append('观察日期缺失')
        statuses[metric]=dict(complete=not reasons,reason='；'.join(reasons),metric_window=_window_json(month,metric),observation_date=block.get('observation_date'),source_hash=sha256(encode(block.get('sources',[])).encode()).hexdigest())
        groups=defaultdict(list)
        for day in days:
            for row in day.get('rows',[]):
                if row.get('p0'):continue
                no=str(row.get('supplier_no') or '').strip()
                if row.get('identity','partner')!='partner' or not no:
                    issues.append(dict(metric=metric,supplier=row.get('supplier'),reason='供应商未唯一匹配合作业务编号'));continue
                registry.setdefault(no,dict(supplier_no=no,supplier=row.get('supplier') or no,owner=row.get('owner') or '待匹配'))
                groups[no].append(row)
        collected[metric]=groups
    for member in bundle.get('suppliers',[]):
        if member.get('supplier_no'):registry.setdefault(member['supplier_no'],{k:member.get(k) for k in ('supplier_no','supplier','owner')})
    feedback=defaultdict(dict);feedback_bad=set();expected_weeks=set(expected_week_starts(month))
    for item in bundle.get('feedback',[]):
        monday=date.fromisoformat(item['week_start'])
        if monday.weekday()!=0:raise ValueError('负反馈周归属必须为周一')
        if monday.isoformat() not in expected_weeks:continue
        no=item.get('supplier_no');score=_number(item.get('score'))
        if not no or score is None or score>5:feedback_bad.add(no);continue
        if monday in feedback[no]:feedback_bad.add(no)
        feedback[no][monday]=score
        registry.setdefault(no,dict(supplier_no=no,supplier=item.get('supplier') or no,owner=item.get('owner') or '待匹配'))
    rows=[]
    for no,member in sorted(registry.items()):
        values={};row_status={k:dict(v) for k,v in statuses.items()}
        for metric in DELAYS:
            records=collected[metric].get(no,[])
            keys=('amount',) if metric=='procurement' else ('numerator','denominator')+ (('late_net',) if metric=='timeliness' else ())
            totals={k:Decimal(0) for k in keys}
            if not statuses[metric]['complete']:totals={k:None for k in keys}
            else:
                for record in records:
                    for k in keys:
                        n=_number(record.get(k))
                        if n is None or record.get('reason'):
                            totals[k]=None;row_status[metric].update(complete=False,reason=record.get('reason') or '金额或原始计数缺失、异常')
                        elif totals[k] is not None:totals[k]+=n
            if metric!='procurement':
                n,d=totals['numerator'],totals['denominator']
                totals['rate']=n/d if n is not None and d is not None and d>0 else None
                if metric!='shortage' and n is not None and d is not None and n>d:
                    totals['rate']=None;row_status[metric].update(complete=False,reason='原始分子超过分母')
            values[metric]=totals
        s,t,r,p=(values[k] for k in ('shortage','timeliness','refund','procurement'))
        fines=dict(shortage=None,timeliness=None,refund=None,feedback=None)
        if s['rate'] is not None:
            tier=Decimal(0) if s['rate']<=Decimal('.01') else Decimal('.0025') if s['rate']<=Decimal('.03') else Decimal('.005') if s['rate']<=Decimal('.05') else Decimal('.01')
            fines['shortage']=Decimal(0) if tier==0 else None if p['amount'] is None else p['amount']*tier
        if t['rate'] is not None:fines['timeliness']=Decimal(0) if t['rate']>=Decimal('.995') else None if t['late_net'] is None else t['late_net']*Decimal('.1')
        if r['rate'] is not None:fines['refund']=Decimal(0) if r['rate']<=Decimal('.005') else r['numerator']*Decimal('.1')
        for metric,val in (('shortage',s),('timeliness',t),('refund',r)):
            if row_status[metric]['complete'] and val['numerator']==0 and val['denominator']==0:
                fines[metric]=Decimal(0)
                row_status[metric]['reason']='完整来源证明无业务，免考；比率保持空值'
        missing_weeks=sorted(set(expected_week_starts(month))-{d.isoformat() for d in feedback[no]})
        row_status['feedback']=dict(complete=bundle.get('feedback_complete') is True and no not in feedback_bad and not missing_weeks,missing_weeks=missing_weeks,reason='归属周评分缺失或冲突' if missing_weeks or no in feedback_bad else '')
        if row_status['feedback']['complete']:
            fines['feedback']=sum((Decimal(2000) if v==0 else Decimal(1000) if v<=1 else Decimal(500) if v<=2 else Decimal(0) for v in feedback[no].values()),Decimal(0))
        rendered={k:_money(v) for k,v in fines.items()}
        rendered['total']=_money(sum((Decimal(v) for v in rendered.values()),Decimal(0))) if all(v is not None for v in rendered.values()) else None
        rows.append(dict(member,shortage_rate=None if s['rate'] is None else str(s['rate']),timely_rate=None if t['rate'] is None else str(t['rate']),refund_rate=None if r['rate'] is None else str(r['rate']),procurement=None if p['amount'] is None else str(p['amount']),fines=rendered,source_status=row_status,raw_totals={m:{k:None if v is None else str(v) for k,v in val.items()} for m,val in values.items()}))
    complete=all(x['complete'] for x in statuses.values()) and not issues and bundle.get('feedback_complete') is True and all(r['fines']['total'] is not None for r in rows)
    return dict(month=month,status='complete' if complete else 'waiting',period=dict(start=period[0].isoformat(),end=period[1].isoformat()),rows=rows,metric_status=statuses,expected_week_starts=expected_week_starts(month),issues=issues,version=VERSION)


def _atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.'+uuid4().hex+'.tmp');temp.write_text(encode(value),encoding='utf-8');temp.replace(path)


class ScoreMonthlyManager:
    """独立串行队列。start只启后台线程；run为显式同步修订，run_due跳过成功月份。"""
    def __init__(self,data_dir,source_factory=None,clock=None):
        self.data_dir=Path(data_dir).resolve();self.folder=self.data_dir/'supplier_score/monthly'
        self.source_factory=source_factory;self.clock=clock or shanghai_clock
        self.lock=threading.Lock();self.stop_event=threading.Event();self.thread=None

    def _today(self):
        value=self.clock();return value.date() if isinstance(value,datetime) else value

    def _read(self,month,name):
        assessment_period(month);path=self.folder/month/name
        if not path.is_file():return None
        value=json.loads(path.read_text(encoding='utf-8'))
        if value.get('version') not in (VERSION,LEGACY_SHORTAGE_VERSION) or value.get('month')!=month:raise ValueError('月结果版本或月份不一致')
        body={k:v for k,v in value.items() if k!='result_sha256'}
        if value.get('result_sha256')!=sha256(encode(body).encode()).hexdigest():raise ValueError('月结果内容摘要不一致')
        if value.get('shortage_revocation_version','')!=revocation_version(_month_revocations(self.data_dir,month)):return None
        return value

    def latest(self,month):return self._read(month,'latest.json')
    def latest_status(self,month):return self._read(month,'latest_status.json')

    def _attempt_key(self,month,revocations=None):
        rows=[];path=self.data_dir/'results.sqlite3'
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as c:
                c.execute('PRAGMA query_only=ON')
                if c.execute("select 1 from sqlite_master where type='table' and name='feedback_versions'").fetchone():
                    rows=c.execute("select id,start,end,revision,payload from feedback_versions where kind='period' and substr(start,1,7)=? order by start,revision,id",(month,)).fetchall()
        rules=_month_revocations(self.data_dir,month) if revocations is None else revocations
        return sha256(encode(dict(observation=self._today().isoformat(),feedback=rows,
                                  shortage_revocation_version=revocation_version(rules))).encode()).hexdigest()

    def run(self,month,progress=None):
        first,last=assessment_period(month)
        if self._today()<=last:return dict(month=month,status='not_mature',period=dict(start=first.isoformat(),end=last.isoformat()),rows=[])
        with self.lock:
            revocations=_month_revocations(self.data_dir,month)
            attempt_key=self._attempt_key(month,revocations)
            run_id=self._today().strftime('%Y%m%d')+'-'+uuid4().hex
            out=self.folder/month/run_id;out.mkdir(parents=True)
            progress=progress or (lambda message:None)
            try:
                source=self.source_factory(self.data_dir,out,self.clock) if self.source_factory else DefaultMonthlySource(self.data_dir,out,self.clock,revocations=revocations)
                bundle=source.prepare(month,{m:metric_window(month,m) for m in DELAYS},progress)
                result=aggregate_month(month,bundle)
                result['sources']=bundle
            except Exception as exc:
                # OSS、SRM及文件解析器的异常不一定继承OSError；均保留本次失败版本供核查。
                result=dict(month=month,status='waiting',period=dict(start=first.isoformat(),end=last.isoformat()),rows=[],reason=str(exc),version=VERSION)
            result.update(run_id=run_id,computed_at=self._today().isoformat(),version=VERSION,attempt_key=attempt_key,
                          shortage_revocation_version=revocation_version(revocations),
                          shortage_revocation_ids=[r['id'] for r in revocations])
            result['result_sha256']=sha256(encode(result).encode()).hexdigest()
            _atomic(out/'result.json',result);_atomic(self.folder/month/'latest_status.json',result)
            if result['status']=='complete':_atomic(self.folder/month/'latest.json',result)
            return result

    def run_due(self):
        today=self._today();month=START.replace(day=1);results=[]
        while month<today.replace(day=1):
            label=month.strftime('%Y-%m')
            previous=self.latest_status(label)
            if self.latest(label) is None and (previous is None or previous.get('attempt_key')!=self._attempt_key(label)):results.append(self.run(label))
            month=(month.replace(day=28)+timedelta(days=4)).replace(day=1)
        return results

    def start(self):
        if self.thread and self.thread.is_alive():return
        self.stop_event.clear()
        def loop():
            while not self.stop_event.is_set():
                try:self.run_due()
                except Exception:pass  # 等待下一轮，单次run仍保留来源等待状态。
                self.stop_event.wait(900)
        self.thread=threading.Thread(target=loop,name='月履约重算',daemon=True);self.thread.start()

    def close(self):self.stop_event.set()


def public_results(data_dir):
    folder=Path(data_dir)/'supplier_score/monthly';output=[]
    if not folder.is_dir():return output
    for item in sorted(folder.iterdir()):
        if not item.is_dir():continue
        try:
            manager=ScoreMonthlyManager(data_dir);result=manager.latest(item.name)
            if result is None:result=manager.latest_status(item.name)
            if result is None:continue
            rows=[]
            for row in result.get('rows',[]):
                safe={k:row.get(k) for k in ('supplier_no','supplier','owner','shortage_rate','timely_rate','refund_rate','procurement','fines')}
                safe['source_status']={m:dict(complete=s.get('complete'),reason='来源齐备' if s.get('complete') else '来源或金额依据待核查') for m,s in row.get('source_status',{}).items()}
                rows.append(safe)
            output.append(dict(month=result['month'],status=result['status'],period=result['period'],rows=rows,
                               result_version=result['result_sha256']))
        except (ValueError,OSError,KeyError):continue
    return output


def select_fresh_pair(objects,observed,role,start,end):
    """自定义考核业务窗：仅本次真实观察日、同业务范围的完整双源。"""
    from .monthly_order_batches import _window
    old={};new={}
    for record in objects:
        kind='new' if '/procurementV2Excel/' in record['key'] else 'old'
        try:window=_window(record,kind,observed,role)
        except (ValueError,KeyError):continue
        if window[0]<=start<=end<=window[1]:(new if kind=='new' else old)[window]=record
    pairs=[(old[w],new[w]) for w in old.keys() & new.keys()]
    if not pairs:raise FileNotFoundError('等待本次观察日同业务区间且覆盖完整考核窗的新旧订单双源')
    return min(pairs,key=lambda p:((__import__('re').search(r'(20\d{6})-(20\d{6})',p[0]['key']).group(0)),p[0]['key']))


def merge_supplier_rows(rows,metric):
    """先按业务编号合并别名贡献，异常SKU金额随后只向每主体附加一次。"""
    groups={}
    fields=('amount',) if metric=='procurement' else ('numerator','denominator')
    for row in rows:
        no=row.get('supplier_no')
        if not no:continue
        target=groups.setdefault(no,{k:row.get(k) for k in ('supplier_no','supplier','owner','identity')})
        if target.get('owner')!=row.get('owner'):target['owner']='待匹配'
        for key in fields:
            old=_number(target.get(key,'0'));n=_number(row.get(key))
            target[key]=None if old is None or n is None else str(old+n)
    return list(groups.values())


class DefaultMonthlySource:
    """真实源适配。缺品按历史计划/货源/主档逐日重读，订单用当前新观察双源。

    原引擎输出只在本次版本目录生成；任何订单冲突、缺失金额均使对应指标待核查。
    """
    def __init__(self,data_dir,run_dir,clock,*,revocations=None):
        self.data_dir=Path(data_dir);self.out=Path(run_dir);self.clock=clock
        self.revocations=revocations

    def prepare(self,month,windows,progress):
        from .remote_sources import RemoteSources,read_json
        from .inputs import fingerprint
        from .shortage import calculate_shortage
        settings=read_json(self.data_dir/'automation/settings.json')
        if not settings.get('rules_path') or not settings.get('workbench_root'):raise FileNotFoundError('等待自动来源配置及已确认关键词规则')
        remote=RemoteSources(settings,self.data_dir/'automation/sources');remote.connect()
        value=self.clock();today=value.date() if isinstance(value,datetime) else value
        bundle=dict(metrics={},feedback=[],feedback_complete=False,suppliers=[])
        revocations=_month_revocations(self.data_dir,month) if self.revocations is None else self.revocations
        def evidence(data):return data['provenance']['files']
        # 缺品必须重读原业务日来源，不能读取results表或复用日报率。
        metric='shortage';block=dict(complete=True,days=[],sources=[],observation_date=today.isoformat())
        try:
            for business in _days(*windows[metric]):
                assessment=business+timedelta(days=1)
                inputs=remote.prepare(assessment.isoformat(),metric,progress)
                target=self.out/metric/business.isoformat()
                data=calculate_shortage(inputs,target,progress=progress)
                business_day=business.isoformat()
                rows=self._shortage_rows(data,in_window(revocations,business_day,business_day))
                block['days'].append(dict(business_date=business.isoformat(),rows=rows,observation_date=assessment.isoformat()))
                block['sources'].extend(evidence(data))
                _atomic(target/'原始重算摘要.json',data)
        except (OSError,ValueError,ConnectionError) as exc:block.update(complete=False,reason=str(exc))
        bundle['metrics'][metric]=block
        # 覆盖揽收与采购支付窗的并集，每个指标仍按自己的业务日窗口计算。
        try:
            objects=remote.objects(f'env/prod/primateExcel/{today:%Y%m}/{today:%d}/order/export/file/')+remote.objects(f'env/prod/procurementV2Excel/{today:%Y%m}/{today:%d}/order/export/file/')
            payment_start=min(windows[m][0] for m in ('timeliness','procurement'))
            payment_end=max(windows[m][1] for m in ('timeliness','procurement'))
            partitions={};proofs={}
            for role,a,b in [('payment',payment_start,payment_end),('refund',*windows['refund']),('local',*windows['procurement'])]:
                try:partitions[role],proofs[role]=self._partition(remote,objects,today,role,a,b,progress)
                except (FileNotFoundError,ValueError,ConnectionError,OSError) as exc:proofs[role]=dict(reason=str(exc))
            folder=self.out/'relations';folder.mkdir(parents=True)
            mapping,history=self._monthly_mapping(remote,today,min(a for a,b in windows.values()),folder)
            for metric in ('timeliness','procurement','refund'):
                block=dict(complete=True,days=[],sources=[],observation_date=today.isoformat())
                required=('payment','local') if metric=='procurement' else ('payment',) if metric=='timeliness' else ('refund',)
                missing=[r for r in required if r not in partitions]
                if missing:
                    block.update(complete=False,reason='；'.join(proofs[r]['reason'] for r in missing));bundle['metrics'][metric]=block;continue
                block['sources']=[p for r in required for p in proofs[r]]+[fingerprint(mapping,'mapping'),fingerprint(history,'history')]
                try:self._orders(metric,windows[metric],partitions,mapping,history,today,block,progress,category_master=remote.category_master)
                except (ValueError,FileNotFoundError,OSError) as exc:block.update(complete=False,reason=str(exc))
                bundle['metrics'][metric]=block
        except (ValueError,FileNotFoundError,ConnectionError,OSError) as exc:
            for metric in ('timeliness','procurement','refund'):bundle['metrics'][metric]=dict(complete=False,reason=str(exc))
        self._feedback(bundle,month)
        return bundle

    def _monthly_mapping(self,remote,today,earliest,folder):
        """扩展SRM原接口的30日历史查询，覆盖本月所有原业务日，不改变日报接口。"""
        from .inputs import fingerprint
        folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
        cursor=today;mapping=None;versions={};proofs=[]
        while True:
            target=folder/cursor.isoformat();target.mkdir(parents=True,exist_ok=True)
            current,history=remote.mapping(cursor,target)
            if mapping is None:mapping=current
            payload=json.loads(Path(history).read_text(encoding='utf-8-sig'))
            proofs.append(fingerprint(history,'srm_history_slice'))
            for row in payload['tables']['srm_supplier_history']:
                key=tuple(str(row.get(k) or '') for k in ('supplier_no','supplier_id','version','valid_from'))
                if key in versions and encode(versions[key])!=encode(row):raise ValueError('SRM历史版本在本次查询期间变化，等待重新核查')
                versions[key]=row
            if cursor-timedelta(days=30)<=earliest:break
            cursor-=timedelta(days=30)
        combined=folder/'考核业务窗完整历史.json'
        _atomic(combined,dict(read_only=True,history_start=earliest.isoformat(),observed_at=today.isoformat(),sources=proofs,tables=dict(srm_supplier_history=list(versions.values()))))
        return mapping,combined

    def _partition(self,remote,objects,observed,role,start,end,progress):
        from .source_files import write_merged_manifest
        from .refund import REFUND_CHANNEL
        from .monthly_order_source import partition_orders
        old,new=select_fresh_pair(objects,observed,role,start,end);records=[];paths=[]
        for obj in (old,new):
            path,record=remote.acquire(obj,progress);paths.append(path);records.append(record)
        folder=self.out/'orders'/role;folder.mkdir(parents=True)
        manifest=write_merged_manifest(*paths,folder/'双源合并.json',['渠道订单编号','mtSku'],evidence=records,
                                       eligible_channels=[REFUND_CHANNEL] if role=='refund' else None)
        partition=partition_orders(manifest,folder/'订单分区.sqlite3',start.isoformat(),end.isoformat(),'下单时间' if role=='local' else '支付时间',progress)
        return partition,records

    @staticmethod
    def _shortage_rows(data,revocations=()):
        import pyarrow.parquet as pq
        from .assessment_rules import merchant_reason
        totals=defaultdict(lambda:dict(numerator=set(),denominator=set()))
        members={};pending={}
        for role in ('web_shortage','batch_shortage','web_supply'):
            for batch in pq.ParquetFile(data['details'][role]).iter_batches(batch_size=50000):
                for row in batch.to_pylist():
                    no=row.get('supplier_no')
                    if row.get('identity')=='pending' or row.get('identity')=='partner' and not no:
                        pending.setdefault(row.get('supplier'),{k:row.get(k) for k in ('supplier_no','supplier','owner','identity')})
                        continue
                    if row.get('identity')!='partner':continue
                    members.setdefault(no,{k:row.get(k) for k in ('supplier_no','supplier','owner','identity')})
                    if role=='web_supply':totals[no]['denominator'].add(row['牵牛花sku'])
                    elif merchant_reason(row.get('二级分类')) and not revoked_shortage(revocations,row):
                        totals[no]['numerator'].add(row['牵牛花sku'])
        return [dict(member,numerator=str(len(totals[no]['numerator'])),denominator=str(len(totals[no]['denominator']))) for no,member in members.items()]+list(pending.values())

    def _orders(self,metric,window,partitions,mapping,history,today,block,progress,*,category_master=None):
        import pyarrow.parquet as pq
        from .monthly_order_source import make_view,view_rows,view_headers
        from .timeliness import calculate_timeliness, category_assessment_date
        from .refund import REFUND_CHANNEL, calculate_refund
        from .procurement import calculate_procurement
        from .monthly_late_basis import calculate_late_basis
        role='refund' if metric=='refund' else 'payment';partition=partitions[role]
        required=('payment','local') if metric=='procurement' else (role,)
        for source_role in required:
            source=partitions[source_role]
            conflicts = source.get('payment_date_conflict_count', 0)
            if metric == 'refund':
                conflicts = source['payment_date_conflicts_by_channel'].get(REFUND_CHANNEL, 0)
            if conflicts or source.get('invalid_date_metric_counts',{}).get(metric):raise ValueError('订单日期冲突或无法证明目标业务范围：'+source_role)
        for business in _days(*window):
            target=self.out/metric/business.isoformat();target.mkdir(parents=True)
            view=make_view(partition,business.isoformat(),target/'支付日视图.json')
            inputs=dict(orders_path=str(view),business_date=business.isoformat(),observation_date=today.isoformat(),mapping_date=today.isoformat(),mapping_path=str(mapping),srm_history_path=str(history))
            if metric=='timeliness':
                category_day=category_assessment_date(inputs['business_date'])
                if category_day:
                    if category_master is None:raise FileNotFoundError('等待考核日商品主档')
                    master,record=category_master(category_day,progress)
                    inputs.update(category_master_path=str(master),category_master_date=category_day.isoformat())
                    block['sources'].append(record)
                data=calculate_timeliness(inputs,target,reader=view_rows,header_reader=view_headers,assessment=True,assessment_basis='pickup48h',progress=progress)
                if data['provenance'].get('timeliness_basis')!='pickup48h':raise ValueError('揽收引擎尚未确认48H有效揽收版本，禁止沿用发货口径')
            elif metric=='refund':data=calculate_refund(inputs,target,reader=view_rows,progress=progress)
            else:
                local=make_view(partitions['local'],business.isoformat(),target/'渠道下单日视图.json')
                data=calculate_procurement(dict(inputs,local_orders_path=str(local),local_orders_date=business.isoformat()),target,reader=view_rows,progress=progress)
            rows=merge_supplier_rows([dict(r) for r in data['supplier_rows'] if not r.get('p0')],metric);lookup={r.get('supplier_no'):r for r in rows}
            if metric=='timeliness':
                late=[]
                for batch in pq.ParquetFile(data['details']['timeliness_orders']).iter_batches(batch_size=50000):
                    for r in batch.to_pylist():
                        if r['identity']=='partner' and r['supplier_no'] and r['备注状态']!='准时发货':late.append(dict(channel=r['采购渠道'],order_no=r['渠道订单编号'],sku=r['mtSku'],supplier_no=r['supplier_no']))
                if late:
                    # 分区外同单SKU仍属于整单权重；禁止把整单实付全分给窗内残缺权重。
                    path=Path(partition['database']['path']).resolve()
                    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as connection:
                        connection.execute('PRAGMA query_only=ON')
                        for channel,order_no in {(r['channel'],r['order_no']) for r in late}:
                            outside=connection.execute('SELECT 1 FROM payment_dates WHERE channel=? AND order_no=? AND (business<? OR business>?) LIMIT 1',(channel,order_no,partition['start'],partition['end'])).fetchone()
                            if outside:raise ValueError('异常SKU的完整订单含分区外支付日，整单实付分摊依据待核查')
                basis=calculate_late_basis(partition,late)
                _atomic(target/'异常SKU净实付依据.json',basis)
                for no,row in lookup.items():
                    val=basis['by_supplier'].get(no,dict(amount='0'));row['late_net']=val['amount']
                    if val['amount'] is None:row['reason']='全单实付分摊或成功退款依据待核查'
                if not basis['complete']:block['complete']=False;block['reason']='异常SKU实付依据不完整'
            if metric=='procurement':
                # 原引擎会排除异常行；月罚款必须保留该主体待核查，不能据排除后的金额罚款。
                for batch in pq.ParquetFile(data['details']['procurement_exceptions']).iter_batches(batch_size=50000):
                    for item in batch.to_pylist():
                        if item.get('identity')!='partner' or not item.get('supplier_no'):continue
                        no=item['supplier_no'];row=lookup.get(no)
                        if row is None:
                            row={k:item.get(k) for k in ('supplier_no','supplier','owner','identity')};rows.append(row);lookup[no]=row
                        row.update(amount=None,reason=item.get('issues') or '采购净额异常')
            pending={}
            detail=data['details'][{'timeliness':'timeliness_orders','refund':'refund_orders','procurement':'procurement'}[metric]]
            for batch in pq.ParquetFile(detail).iter_batches(batch_size=50000):
                for item in batch.to_pylist():
                    if item.get('identity')=='pending' or item.get('identity')=='partner' and not item.get('supplier_no'):
                        pending.setdefault(item.get('supplier'),{k:item.get(k) for k in ('supplier_no','supplier','owner','identity')})
            rows.extend(pending.values())
            block['days'].append(dict(business_date=business.isoformat(),rows=rows))
            _atomic(target/'原始重算摘要.json',data)

    def _feedback(self,bundle,month):
        from .supplier_score import catalogue,_feedback
        from .inputs import fingerprint
        path=self.data_dir/'results.sqlite3'
        if not path.is_file():return
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as connection:
            connection.execute('PRAGMA query_only=ON');connection.execute('BEGIN')
            roster,aliases=catalogue(connection)
            bundle['suppliers']=[{k:v.get(k) for k in ('supplier_no','supplier','owner')} for v in roster.values()]
            bundle['feedback']=[r for r in _feedback(connection,roster,aliases,strict=True) if r['week_start'].startswith(month)]
        bundle['feedback_source']=fingerprint(path,'feedback');bundle['feedback_complete']=True
