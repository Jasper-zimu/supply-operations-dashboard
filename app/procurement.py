"""采购净金额独立引擎；原商品金额仅计一次，退款按业务键及退款编号合并。"""
from collections import defaultdict, Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import pyarrow as pa
import pyarrow.parquet as pq
from .inputs import fingerprint
from .shortage import load_mapping, apply_srm, match_key, supplier_identifiers
from .source_files import LOCAL_PURCHASE_CHANNELS
from .xlsx_reader import iter_rows

FIELDS=['采购渠道','渠道订单编号','mtSku','支付时间','发货时间','供应商名称','支付状态','订单状态','订单商品实际补货数','采购成本/元','退款单号','退款时间','退款数量','退款状态','退款金额/元','下单时间']
REF=['退款单号','退款时间','退款数量','退款状态','退款金额/元']
def decimal(v):
    try:
        d=Decimal(str(v).strip().replace(',',''))
        return d if d.is_finite() else None
    except (InvalidOperation,ValueError):return None
def parsed(v):
    try:return datetime.fromisoformat(str(v).strip())
    except ValueError:return None

def calculate_procurement(inputs,output_dir,p0_skus=None,progress=None,*,reader=None):
    day=date.fromisoformat(inputs['business_date']);observation=date.fromisoformat(inputs['observation_date'])
    if observation<day:raise ValueError('观察日期不能早于采购业务日期')
    date.fromisoformat(inputs['mapping_date'])
    if inputs.get('p0_month',day.strftime('%Y-%m'))!=day.strftime('%Y-%m'):raise ValueError('P0月份与原支付月份不一致')
    local_path=Path(inputs['local_orders_path'])
    scope=re.search(r'(20\d{6})-(20\d{6})',local_path.stem)
    declared=inputs.get('local_orders_date')
    if not ((scope and scope[1]==scope[2]==day.strftime('%Y%m%d')) or declared==day.isoformat()):
        raise ValueError('地采须为已明确范围的渠道下单单日源，提供local_orders_date或单日来源文件名')
    out=Path(output_dir).resolve();out.mkdir(parents=True,exist_ok=True)
    files=[fingerprint(inputs[k+'_path'],k) for k in ('orders','local_orders','mapping')]
    mapping=load_mapping(inputs['mapping_path'],inputs['mapping_date'])
    if inputs.get('srm_history_path'):
        files.append(fingerprint(inputs['srm_history_path'],'srm_history'));apply_srm(mapping,inputs['srm_history_path'],day.isoformat())
    groups=defaultdict(list);locals=[];counts=Counter()
    for role in ('orders','local_orders'):
        if progress:progress('扫描采购输入：'+role)
        required=['采购渠道','mtSku','订单商品实际补货数','采购成本/元','订单状态','供应商名称']
        if role=='orders':required+=['支付时间','支付状态','渠道订单编号']
        for r in (reader or iter_rows)(inputs[role+'_path'],required=required,optional=[f for f in FIELDS if f not in required]):
            counts[role+'_rows']+=1;r['_source_role']=role
            ch=r['采购渠道'].strip().upper();r['采购渠道']=ch
            if (role=='orders' and ch not in {'1688','PDD'}) or (role=='local_orders' and ch not in LOCAL_PURCHASE_CHANNELS):continue
            if not r['mtSku']:counts['missing_sku']+=1;continue
            if role=='orders':
                pay=parsed(r.get('支付时间'))
                if not pay or pay.date()!=day:counts['out_of_date']+=1;continue
                if not r.get('渠道订单编号'):counts['missing_order']+=1;continue
                groups[(ch,r['渠道订单编号'],r['mtSku'])].append(r)
            else:locals.append([r])
    totals=defaultdict(Decimal);sup=defaultdict(Decimal);own=defaultdict(Decimal);details=[];exceptions=[];p0=set(p0_skus or ())
    for group in list(groups.values())+locals:
        web=group[0]['_source_role']=='orders';counts['duplicate_web_rows']+=len(group)-1 if web else 0
        selected=min(group,key=lambda r:(parsed(r.get('发货时间')) or datetime.max,r['_source_row']))
        r=dict(selected);issues=[]
        for field in ('订单商品实际补货数','采购成本/元','支付状态','订单状态','供应商名称'):
            if len({x.get(field,'') for x in group})>1:issues.append('副本字段冲突：'+field)
        valid=(r.get('支付状态')=='先款已支付' and '取消' not in r['订单状态'] and r['订单状态'] not in {'全额退款','整单全额退款'}) if web else r['订单状态'] in {'下单待发货','未款已发货'}
        events={}
        for copy in group:
            if not any(copy.get(k) for k in REF):continue
            arrays={k:str(copy.get(k,'')).replace('\r\n','\n').replace('\r','\n').split('\n') for k in REF}
            if len({len(v) for v in arrays.values()})>1:issues.append('退款数组错位');continue
            for i in range(len(arrays[REF[0]])):
                e={k:arrays[k][i].strip() for k in REF}
                if e['退款状态']!='退款成功':continue
                a=decimal(e['退款金额/元']);rid=e['退款单号']
                if not rid or a is None:issues.append('成功退款缺编号或金额');continue
                signature=(a,e['退款数量'],e['退款时间'])
                if rid in events and events[rid]!=signature:issues.append('同SKU退款编号冲突')
                events[rid]=signature
        qty=decimal(r['订单商品实际补货数']);cost=decimal(r['采购成本/元'])
        if qty is None or cost is None:issues.append('商品金额字段异常')
        raw=qty*cost if qty is not None and cost is not None else None
        refund=sum((e[0] for e in events.values()),Decimal(0));net=raw-refund if raw is not None else None
        m=mapping['suppliers'].get(match_key(r.get('供应商名称','')))
        supplier=(m.get('code') or m['supplier']) if m else r.get('供应商名称','')
        identity=m['identity'] if m else 'pending';owner=m['owner'] if m else '待匹配'
        record=dict(business_date=day.isoformat(),observation_date=observation.isoformat(),supplier=supplier,owner=owner,identity=identity,supplier_no=m.get('supplier_no','') if m else '',p0=r['mtSku'] in p0,channel='web' if web else 'local',sku=r['mtSku'],order_no=r.get('渠道订单编号',''),original_amount=str(raw) if raw is not None else None,successful_refund=str(refund),amount=str(net) if net is not None else None,included=bool(valid and not issues),selection_basis='最早可解析发货行，仅原额选行；退款合并所有副本' if web else '渠道下单单日范围，原行逐行',source_rows=json.dumps([{k:x.get(k) for k in ('_source_role','_source_sheet','_source_row')} for x in group],ensure_ascii=False),selected_source_row=r['_source_row'],source_values=json.dumps(group,ensure_ascii=False),refund_events=json.dumps({k:[str(x) for x in v] for k,v in events.items()},ensure_ascii=False),issues='；'.join(sorted(set(issues))),date_basis='支付时间' if web else '渠道下单时间单日来源范围')
        details.append(record)
        if issues:counts['conflict']+=1;exceptions.append(record);continue
        if not valid:counts['excluded_status']+=1;continue
        counts['included']+=1
        if net<0:counts['negative_net']+=1;record['issues']='负净额，保留源值';exceptions.append(record)
        for flag in ([False,True] if record['p0'] else [False]):
            for key in ['procurement','web' if web else 'local']+([identity] if web else []):totals[key,flag]+=net
            if web:
                sup[supplier,owner,identity,flag]+=net;own[owner,identity,flag]+=net
    metrics=[]
    for flag in (False,True):
        for key in ('procurement','web','local','partner','link','pending'):
            unavailable=flag and p0_skus is None
            metrics.append(dict(key=key+('_p0' if flag else ''),label={'procurement':'采购净金额','web':'网采净金额','local':'地采净金额','partner':'集采净金额','link':'网采链接净金额','pending':'待匹配净金额'}[key],amount=None if unavailable else str(totals[key,flag]),unit='money',numerator=None,denominator=None,rate=None,p0=flag,parent=None if key=='procurement' else 'procurement' if key in ('web','local') else 'web',level=1 if key=='procurement' else 2 if key in ('web','local') else 3,dimension={},share=None if unavailable or not totals['procurement',flag] else str(totals[key,flag]/totals['procurement',flag])))
    # 已提供清单时，无P0成交的既有供应商/负责人也是已计算的真实零。
    # 未提供清单时不生成P0分组，以保留待清单语义。
    if p0_skus is not None:
        for supplier, owner, identity, flag in list(sup):
            if not flag:sup.setdefault((supplier,owner,identity,True),Decimal(0))
        for owner, identity, flag in list(own):
            if not flag:own.setdefault((owner,identity,True),Decimal(0))
    supplier_rows=[dict(supplier=s,**supplier_identifiers(mapping,s),owner=o,identity=i,p0=f,amount=str(a),unit='money',numerator=None,denominator=None,rate=None) for (s,o,i,f),a in sup.items() if i=='partner']
    owner_rows=[dict(owner=o,identity=i,p0=f,amount=str(a),unit='money',numerator=None,denominator=None,rate=None) for (o,i,f),a in own.items() if i=='partner']
    paths={}
    schema=pa.schema([(k,pa.bool_() if k in ('p0','included') else pa.int64() if k=='selected_source_row' else pa.string()) for k in (details[0] if details else dict(business_date='',supplier='',owner='',identity='',supplier_no='',p0=False,amount='',original_amount='',successful_refund='',included=False))])
    for role,rows in [('procurement',details),('procurement_exceptions',exceptions)]:
        path=out/(role+'.parquet');pq.write_table(pa.Table.from_pylist(rows,schema=schema),path,compression='zstd');paths[role]=str(path)
    for f in files:
        st=Path(f['path']).stat()
        if (st.st_size,st.st_mtime_ns)!=(f['size'],f['mtime_ns']):raise ValueError('计算期间输入发生变化')
    engines=[fingerprint(Path(__file__).with_name(name),'engine_source') for name in ('procurement.py','source_files.py')]
    return dict(business_date=day.isoformat(),metrics=metrics,supplier_rows=supplier_rows,owner_rows=owner_rows,details=paths,mapping=mapping,provenance=dict(files=files,counts=dict(counts),business_date=day.isoformat(),observation_date=observation.isoformat(),mapping_date=inputs['mapping_date'],p0_month=day.strftime('%Y-%m'),p0_status='已提供' if p0_skus is not None else '待清单',engine_version='procurement-20261120.1',local_orders_date=day.isoformat(),result_kind='新口径历史补算，非原日已发布结果',engine_sources=engines))
