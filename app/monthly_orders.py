"""独立月订单指标候选：固定观察源、统一七日主体、累计原分子分母。"""
from collections import defaultdict
from datetime import date,timedelta
from decimal import Decimal
from hashlib import sha256
import json
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook
import pyarrow.parquet as pq

from .assessment_data import month_bounds
from .automation import shanghai_clock
from .inputs import fingerprint
from .monthly_order_batches import VERSION as BATCH_VERSION,business_window,_window
from .monthly_order_source import partition_orders,make_view,view_rows,view_headers
from .presentation import normalized_metrics
from .shortage import match_key
from .storage import encode
from .timeliness import calculate_timeliness
from .procurement import calculate_procurement
from .refund import REFUND_CHANNEL, calculate_refund
from .monthly_late_basis import calculate_late_basis
from .monthly_order_run import OrderRun

VERSION='monthly-orders-20261112.1'
ENGINE_NAMES=('monthly_orders.py','monthly_order_run.py','monthly_order_source.py','monthly_order_batches.py','monthly_late_basis.py','monthly_cohort.py','cohort_aliases.py','monthly_feedback.py','monthly_review_shortage.py','monthly_reports.py','logic_review.py','timeliness.py','procurement.py','refund.py','assessment_rules.py','shortage.py','inputs.py','xlsx_reader.py','source_files.py','presentation.py','assessment_data.py','automation.py','storage.py')

def _cohort(path,month,current):
    _,_,following=month_bounds(month);due=following+timedelta(days=6)
    proof=fingerprint(path,'monthly_cohort');raw=Path(path).read_bytes()
    if sha256(raw).hexdigest()!=proof['sha256']:raise ValueError('读取期间月度名单发生变化')
    record=json.loads(raw)
    if record.get('purpose')=='review':
        from .monthly_cohort import read_cohort
        record=read_cohort(path)
        observed=date.fromisoformat(record['snapshot_date'])
        if record['month']!=month or not following+timedelta(days=2)<=observed<=current:raise ValueError('复核名单真实时点未成熟或月份不符')
    elif record.get('snapshot_date')!=due.isoformat() or current<due:raise ValueError('须使用正式七日冻结名单，不能借用当前名单')
    if not record.get('id') or not record.get('cohort'):raise ValueError('正式月名单为空或缺少版本')
    identities={};aliases={}
    for item in record['cohort']:
        no=item.get('supplier_no')
        if not isinstance(no,str) or not no or no in identities:raise ValueError('月名单主体业务编号缺失或重复')
        identities[no]=item
    for raw,no in record['aliases'].items():
        key=match_key(raw)
        if key in aliases and aliases[key]!=no:raise ValueError('同一供应商别名对应多个主体')
        aliases[key]=no
    return record,identities,proof

def _validate_batch(batch,month,role,current):
    if batch.get('month')!=month or batch.get('role')!=role or batch.get('engine_version')!=BATCH_VERSION:raise ValueError('订单批次月份、角色或版本不一致')
    observed=date.fromisoformat(batch['observation_date']);_,_,following=month_bounds(month)
    allowed={following+timedelta(days=2)} if role=='refund' else {following+timedelta(days=6),following+timedelta(days=9)}
    if current<observed or (observed<following+timedelta(days=2) if batch.get('review_only') is True else observed not in allowed):raise ValueError('订单批次未到约定观察日')
    if len(batch['sources'])!=2:raise ValueError('订单批次必须保留新旧两源')
    windows=[_window(record,kind,observed,role) for record,kind in zip(batch['sources'],('old','new'))]
    first,last=business_window(month,role)
    if windows[0]!=windows[1] or not windows[0][0]<=first<=last<=windows[0][1]:raise ValueError('订单批次未完整覆盖月范围')
    spec=dict(month=month,role=role,observation=batch['observation_date'],sources=batch['sources'],version=BATCH_VERSION)
    if batch.get('review_only') is True:spec['review_only']=True
    expected_id=sha256(encode(spec).encode()).hexdigest()
    if expected_id!=batch['id']:raise ValueError('订单批次元数据签名不一致')
    actual=fingerprint(batch['manifest_path'],'monthly_manifest')
    if actual['sha256']!=batch['manifest_sha256'] or [x['sha256'] for x in actual.get('sources',[])]!=[x['sha256'] for x in batch['sources']]:raise ValueError('月订单原源或合并清单已变化')

def _mapping(snapshot,cohort,target):
    wb=Workbook();ws=wb.active;ws.title='供应商映射'
    ws.append(['供应商名称','代号','所属供应商编码','负责人','合作状态'])
    for raw,no in snapshot['aliases'].items():
        member=cohort.get(no)
        ws.append([raw,no or '',no or '',(member.get('owner') or '待匹配') if member else '待匹配','合作中' if member else '非合作商'])
    wb.save(target);wb.close()

def _sum(rows,money=False):
    if money:return dict(amount=str(sum((Decimal(str(r['amount'])) for r in rows),Decimal(0))))
    n=sum((Decimal(str(r['numerator'])) for r in rows),Decimal(0));d=sum((Decimal(str(r['denominator'])) for r in rows),Decimal(0))
    return dict(numerator=str(n),denominator=str(d),rate=float(n/d) if d else None)

def calculate_month_orders(month,batches,cohort_path,output_dir,*,p0_skus=None,p0_version=None,today=None,progress=None,metrics=None,partition_cache=None):
    first,last,following=month_bounds(month);current=date.fromisoformat(today) if today else shanghai_clock().date()
    snapshot,cohort,cohort_proof=_cohort(cohort_path,month,current)
    if set(batches)-{'payment','local','refund'}:raise ValueError('未知月订单来源角色')
    selected=set(metrics) if metrics is not None else {'timeliness','procurement','refund'}
    if not selected or selected-{'timeliness','procurement','refund'}:raise ValueError('月订单选择指标无效')
    required=set().union(*({'timeliness':{'payment'},'procurement':{'payment','local'},'refund':{'refund'}}[m] for m in selected))
    batches={role:batch for role,batch in batches.items() if role in required}
    for role in batches:_validate_batch(batches[role],month,role,current)
    if any(b.get('review_only') for b in batches.values()) and snapshot.get('purpose')!='review':raise ValueError('复核订单双源只能配复核名单，不能混入正式月候选')
    if 'payment' in batches and 'local' in batches and batches['payment']['observation_date']!=batches['local']['observation_date']:raise ValueError('采购支付与渠道下单来源不属于同一观察日')
    if p0_skus is not None and not p0_version:raise ValueError('月订单P0名单须锁定版本')
    p0_skus=tuple(p0_skus) if p0_skus is not None else None
    originals=[fingerprint(Path(__file__).with_name(n),'engine_source') for n in ENGINE_NAMES]
    spec=dict(month=month,version=VERSION,batches={k:v['id'] for k,v in sorted(batches.items())},cohort=cohort_proof,
        p0_version=p0_version,p0_contents=None if p0_skus is None else sorted(encode(v) for v in p0_skus),engines=[dict(name=Path(r['path']).name,sha256=r['sha256']) for r in originals],
        selected_metrics=sorted(selected),partition_cache=str(Path(partition_cache).resolve()) if partition_cache is not None else None)
    out=Path(output_dir).resolve()
    with OrderRun(out,spec) as run:
        cached=run.final()
        if cached is not None:_candidate_json(out,cached);return cached
        engines=run.artifact('engines')
        if engines is None:
            engines=[]
            for r in originals:
                target=out/'engines'/r['sha256']/Path(r['path']).name;target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(r['path'],target);archived=fingerprint(target,'engine_source')
                if archived['sha256']!=r['sha256']:raise ValueError('归档期间引擎源文件变化，停止本次运行')
                engines.append(archived)
            run.save_artifact('engines',engines,[r['path'] for r in engines])
        result=_calculate_month_orders(month,batches,out,p0_skus=p0_skus,p0_version=p0_version,progress=progress,
            context=(snapshot,cohort,cohort_proof),engines=engines,source_engines=originals,run=run,selected=selected,required=required,partition_cache=partition_cache)
        _candidate_json(out,result);return result

def _candidate_json(out,base):
    target=out/'月订单候选.json';value=encode(base)
    if target.exists():
        if target.read_text(encoding='utf-8')!=value:raise ValueError('月候选辅助文件已变化，请核对，不自动覆盖')
        return
    with NamedTemporaryFile(suffix='.json',dir=out,delete=False) as f:temp=Path(f.name)
    try:temp.write_text(value,encoding='utf-8');temp.replace(target)
    finally:temp.unlink(missing_ok=True)

def _calculate_month_orders(month,batches,out,*,p0_skus,p0_version,progress,context,engines,source_engines,run,selected,required,partition_cache):
    snapshot,cohort,cohort_proof=context
    missing=sorted(required-set(batches))
    base=dict(month=month,version=VERSION,complete=False,missing_sources=missing,supplier_rows=[],
              metrics_complete=False,fine_basis_complete=False,can_publish=False,points_posted=False,daily_contributions={},cohort=cohort_proof,selected_metrics=sorted(selected))
    mapping=out/'月度冻结映射.xlsx';mapping_proof=run.artifact('mapping')
    if mapping_proof is None:
        _mapping(snapshot,cohort,mapping);mapping_proof=fingerprint(mapping,'mapping');run.save_artifact('mapping',mapping_proof,[mapping])
    partitions={}
    for role,batch in batches.items():
        start,end=business_window(month,role)
        code=[r for r in engines if Path(r['path']).name in ('monthly_order_source.py','timeliness.py','refund.py','inputs.py','xlsx_reader.py','source_files.py')]
        field='下单时间' if role=='local' else '支付时间'
        key=sha256(encode(dict(batch=batch['id'],start=start.isoformat(),end=end.isoformat(),field=field,engines=sorted((Path(r['path']).name,r['sha256']) for r in code))).encode()).hexdigest()
        target=Path(partition_cache).resolve()/(key+'.sqlite3') if partition_cache is not None else out/(role+'.sqlite3')
        partitions[role]=partition_orders(batch['manifest_path'],target,start.isoformat(),end.isoformat(),field,progress,engine_sources=code)
        run.save_artifact('partition:'+role,partitions[role]['database'],[partitions[role]['database']['path']])
    p0=set(map(str,p0_skus or ()));per_supplier=defaultdict(list);per_metric=defaultdict(list)
    late=defaultdict(set);merchant=defaultdict(set);late_records={}
    contributions={};issues=[];statuses={}
    for metric,roles in (('timeliness',('payment',)),('procurement',('payment','local')),('refund',('refund',))):
        if metric not in selected:
            statuses[metric]=dict(complete=False,disabled=True,missing_sources=[],conflicted_sources=[],invalid_date_sources=[]);continue
        absent=[r for r in roles if r not in partitions]
        def date_conflicts(role):
            part=partitions[role]
            if metric=='refund':
                return part['payment_date_conflicts_by_channel'].get(REFUND_CHANNEL,0)
            return part.get('payment_date_conflict_count',0)

        conflicts=[r for r in roles if r in partitions and date_conflicts(r)]
        invalid=[r for r in roles if r in partitions and partitions[r].get('invalid_date_metric_counts',{}).get(metric,0)]
        statuses[metric]=dict(complete=not absent and not conflicts and not invalid,missing_sources=absent,conflicted_sources=conflicts,invalid_date_sources=invalid)
        for role in absent:issues.append(dict(metric=metric,source=role,issue='缺少约定观察来源'))
        for role in conflicts:issues.append(dict(metric=metric,source=role,issue='同一订单SKU存在跨支付日冲突，未擅自选择日期',count=date_conflicts(role),examples=[x for x in partitions[role]['payment_date_conflicts'] if metric!='refund' or x['channel']==REFUND_CHANNEL]))
        for role in invalid:issues.append(dict(metric=metric,source=role,issue='可参与业务的订单日期不可解析，无法证明月份归属',count=partitions[role]['invalid_date_metric_counts'][metric],examples=partitions[role]['invalid_date_examples']))
    for metric,role in (('timeliness','payment'),('procurement','payment'),('refund','refund')):
        start,end=business_window(month,role);cursor=start;contributions[metric]=[]
        if not statuses[metric]['complete']:continue
        while cursor<=end:
            business=cursor.isoformat()
            if progress:progress('月订单指标 '+metric+' · '+business)
            daily=out/metric/business;daily.mkdir(parents=True,exist_ok=True)
            view=make_view(partitions[role],business,daily/'支付日视图.json')
            a=dict(business_date=business,observation_date=batches[role]['observation_date'],mapping_date=snapshot['snapshot_date'],mapping_path=str(mapping),orders_path=str(view),p0_month=cursor.strftime('%Y-%m'),p0_version=p0_version if metric!='refund' else None)
            data=run.day(metric,business);reused=data is not None
            if reused:pass
            elif metric=='timeliness':data=calculate_timeliness(a,daily,p0_skus=p0_skus,progress=progress,reader=view_rows,header_reader=view_headers,assessment=True,assessment_basis='shipping48h')
            elif metric=='procurement':
                local=make_view(partitions['local'],business,daily/'渠道下单日视图.json')
                data=calculate_procurement({**a,'local_orders_path':str(local),'local_orders_date':business},daily,p0_skus=p0_skus,progress=progress,reader=view_rows)
            else:data=calculate_refund(a,daily,p0_skus=None,progress=progress,reader=view_rows)
            if next(x['sha256'] for x in data['provenance']['files'] if x['role']=='mapping')!=mapping_proof['sha256']:raise ValueError('月计算期间冻结映射发生变化')
            rows=normalized_metrics({'metric':metric,'data':data})
            for row in rows:
                if row.get('p0') and (metric=='refund' or p0_skus is None):continue
                per_metric[metric,row['key']].append(row)
            for row in data['supplier_rows']:
                no=row.get('supplier_no');flag=bool(row.get('p0'))
                if no in cohort and row.get('identity')=='partner':per_supplier[no,flag,metric].append(row)
            if metric in ('timeliness','refund'):
                path=data['details']['timeliness_orders' if metric=='timeliness' else 'refund_orders'];file=pq.ParquetFile(path)
                if file.metadata.num_rows:
                    fields=['supplier_no','p0','采购渠道','渠道订单编号','mtSku','备注状态'] if metric=='timeliness' else ['supplier_no','channel','order_no','mt_sku','selected','merchant']
                    for batch_rows in file.iter_batches(columns=fields,batch_size=50000):
                        for r in batch_rows.to_pylist():
                            no=r['supplier_no']
                            if no not in cohort:continue
                            if metric=='timeliness' and r['备注状态']!='准时发货':
                                key=(r['采购渠道'],r['渠道订单编号'],r['mtSku']);late[no,False].add(key)
                                if key in late_records and late_records[key]['supplier_no']!=no:raise ValueError('同未准时订单SKU对应多个正式主体，须核查')
                                late_records[key]=dict(channel=key[0],order_no=key[1],sku=key[2],supplier_no=no,p0=bool(r['p0']))
                                if r['p0']:late[no,True].add(key)
                            elif metric=='refund' and r['selected'] and Decimal(r['merchant'])>0:merchant[no].add((r['channel'],r['order_no'],r['mt_sku']))
            detail=out/metric/business/'保存结果.json'
            if not reused:
                archive={Path(r['path']).name:r for r in engines}
                data['provenance']['engine_sources']=[archive[Path(r['path']).name] for r in data['provenance'].get('engine_sources',[])]
                data['provenance'].update(result_kind='独立月订单日贡献候选，不是原日报',monthly_engine_version=VERSION,
                    mapping_notice='本次实际冻结名单统一归属整月，不回写原日日身份或负责人',scope='固定独立月观察源的逐日贡献，不能替代原日日或MTD')
                data['mapping'].update(status='本次冻结月度名单',note='仅用于独立月候选，不代表原日日身份')
                detail.write_text(encode(data),encoding='utf-8')
                children=[detail,*data['details'].values(),*[r['path'] for r in data['provenance']['files'] if Path(r['path']).is_relative_to(out)]]
                run.save_day(metric,business,data,children)
            contributions[metric].append(dict(business_date=business,observation_date=a['observation_date'],result_path=str(detail),result_sha256=fingerprint(detail,'monthly_daily')['sha256']))
            conflicts=data['provenance'].get('filter_counts',{}).get('conflict',0)
            if conflicts:
                statuses[metric]['complete']=False
                issues.append(dict(metric=metric,business_date=business,issue='原采购引擎记录了副本/退款冲突，须核对排除明细',count=conflicts))
            cursor+=timedelta(days=1)
    basis=calculate_late_basis(partitions['payment'],list(late_records.values())) if statuses['timeliness']['complete'] else dict(complete=False,allocations=[],by_supplier={},adjustments=[],issues=[dict(issue='准时指标来源未齐备或冲突，金额依据待核查')] if 'timeliness' in selected else [])
    p0_amounts=defaultdict(Decimal)
    for value in basis['allocations']:
        key=(value['channel'],value['order_no'],value['sku'])
        if value['is_late'] and late_records[key]['p0']:p0_amounts[value['supplier_no']]+=Decimal(value['net'])
    for no,member in sorted(cohort.items()):
        for flag in (False,True):
            row=dict(supplier_no=no,supplier=member.get('supplier_name'),owner=member.get('owner') or '待匹配',p0=flag)
            for metric in ('timeliness','procurement','refund'):
                unavailable=not statuses[metric]['complete'] or flag and (p0_skus is None or metric=='refund')
                values=per_supplier[no,flag,metric]
                row[metric]=(dict(amount=None) if metric=='procurement' else dict(numerator=None,denominator=None,rate=None)) if unavailable else _sum(values,metric=='procurement')
            row.update(late_sku_count=None if not statuses['timeliness']['complete'] or flag and p0_skus is None else len(late[no,flag]),merchant_refund_sku_count=None if flag or not statuses['refund']['complete'] else len(merchant[no]))
            amount=basis['by_supplier'].get(no,{'amount':'0'})['amount']
            row['untimely_net_amount']=None if not statuses['timeliness']['complete'] or amount is None or flag and p0_skus is None else str(p0_amounts[no]) if flag else amount
            base['supplier_rows'].append(row)
    overall={}
    for (metric,key),rows in per_metric.items():
        if statuses[metric]['complete']:overall.setdefault(metric,{})[key]=_sum(rows,metric=='procurement')
    metric_complete=not issues
    issues.extend({'metric':'timeliness_fine_basis',**issue} for issue in basis['issues'])
    base.update(complete=metric_complete and ('timeliness' not in selected or basis['complete']),metrics_complete=metric_complete,fine_basis_complete=basis['complete'] if 'timeliness' in selected else None,issues=issues,metric_statuses=statuses,overall=overall,daily_contributions=contributions,
                source_batches={k:v['id'] for k,v in batches.items()},source_partitions={k:v['database'] for k,v in partitions.items()},
                late_amount_basis=basis,
                p0_version=p0_version,review_only=snapshot.get('purpose')=='review',monthly_scope='固定真实观察源和冻结名单下的独立月候选；未核准、未核定罚款或积分')
    for record in [cohort_proof,mapping_proof,*engines,*source_engines,*base['source_partitions'].values()]:
        stat=Path(record['path']).stat()
        if (stat.st_size,stat.st_mtime_ns)!=(record['size'],record['mtime_ns']):raise ValueError('月计算期间来源或引擎发生变化')
    base['engine_sources']=engines
    base['mapping_proof']=mapping_proof
    run.save_final(base,run.certified_paths())
    return base
