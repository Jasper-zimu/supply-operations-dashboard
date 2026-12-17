"""商责日批次引擎：专用原额分母、旧首次行认领，归属单独留版。"""
from collections import defaultdict, Counter
from datetime import datetime,timedelta,timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import json
import pyarrow as pa
import pyarrow.parquet as pq
from .inputs import fingerprint
from .xlsx_reader import iter_rows
from .shortage import load_mapping, apply_srm, match_key

def norm(v):return str(v or '').strip()
def dec(v):
    try:
        number=Decimal(norm(v).replace(',','')) if norm(v) else None
        return number if number is not None and number.is_finite() else None
    except InvalidOperation:return None
def lines(v):return str(v or '').replace('\r\n','\n').replace('\r','\n').split('\n')
MERCHANT=['变质腐烂','鼓包','假冒品牌','空包裹','快递/物流无有效跟踪记录','快递/物流一直未送到','卖家发错货','破损','污渍','划痕','商品与描述不符','少货','少配件','未按约定时间发货','已过期','临近保质期','已拒签-卖家未按约定时间发货','已拒签-验货货品有问题','质量问题','发票/赠品/服务问题']
BUYER=['无理由退货','不想买了']
REFUND_CHANNEL = '1688'
REFUND_ENGINE_VERSION = 'refund-1688-20261130.1'
REFUND_CUTOVER_PAYMENT = '2026-10-21'

def parse_time(value):
    value=norm(value)
    if not value:return None
    try:return datetime.fromisoformat(value)
    except ValueError:pass
    for fmt in ['%Y/%m/%d %H:%M:%S','%Y/%m/%d %H:%M','%Y/%m/%d','%Y%m%d']:
        try:return datetime.strptime(value,fmt)
        except ValueError:pass
    try:
        n=float(value)
        if n>=0:return datetime(1899,12,30)+timedelta(days=n)
    except (ValueError,OverflowError):pass
    return None

def strict_bd(value):
    value=norm(value)
    if not value:return None
    try:
        number=Decimal(value)
        return number if number.is_finite() else None
    except InvalidOperation:return None

def evaluate(r,target):
    reasons=r.get('一级申请原因','');typ='UNCLASSIFIED';buyer=False;keyword=''
    for k in MERCHANT:
        if k in reasons:typ='MERCHANT';keyword=k;break
    if typ=='UNCLASSIFIED':
        for k in BUYER:
            if k in reasons:typ='NON_MERCHANT';keyword=k;buyer=True;break
    if typ=='UNCLASSIFIED' and '与卖家协商一致' in reasons:typ='NON_MERCHANT';keyword='与卖家协商一致'
    pay=parse_time(r.get('支付时间'));sign=parse_time(r.get('快递签收时间'));channel=norm(r.get('采购渠道')).upper();payment=norm(r.get('支付状态'));status=norm(r.get('订单状态'))
    qty=strict_bd(r.get('订单商品实际补货数'));cost=strict_bd(r.get('采购成本/元'));raw=qty*cost if qty is not None and cost is not None else Decimal(0)
    exc=None
    if not pay or pay.date().isoformat()!=target:exc='PAY_DATE_INVALID'
    elif channel!=REFUND_CHANNEL:exc='CHANNEL_NOT_APPLICABLE'
    elif not norm(r.get('mtSku')):exc='MT_SKU_BLANK'
    elif payment in {'未支付','全额退款'}:exc='PAY_STATUS_EXCLUDED'
    elif payment=='先款已支付' and status in {'待分享','手动取消订单'}:exc='PREPAID_ORDER_STATUS_EXCLUDED'
    elif not sign and typ!='MERCHANT':exc='UNSIGNED_NO_MERCHANT_REASON'
    denominator=raw if exc is None else Decimal(0)
    valid=exc is None
    fields=['退款单号','退款时间','退款数量','退款诉求','一级申请原因','二级申请原因','退款状态','退款金额/元']
    arrays={k:lines(r.get(k)) for k in fields} if channel==REFUND_CHANNEL else {};total=Decimal(0);times=[]
    for i in range(max(map(len,arrays.values()), default=0)):
        get=lambda k:arrays[k][i] if i<len(arrays[k]) else ''
        if '退款成功' not in get('退款状态'):continue
        text=norm(get('退款金额/元'));amount=dec(text)
        if text and amount is None:raise ValueError(f'成功金额不可解析：{r.get("_source_sheet",r.get("_sheet"))}/{r.get("_source_row",r.get("_row"))}')
        if amount is not None:total+=amount
        t=parse_time(get('退款时间'))
        if t:times.append(t)
    earliest=min(times) if times else None;merchant=Decimal(0);non=Decimal(0)
    effective='NON_MERCHANT' if typ=='UNCLASSIFIED' and sign else typ
    if valid:
        if total==0:exc='NO_SUCCESSFUL_REFUND'
        elif not earliest:exc='NO_PARSEABLE_SUCCESS_REFUND_TIME'
        elif earliest-pay<=timedelta(hours=24):exc='REFUND_WITHIN_24_HOURS'
        elif buyer:exc='买家原因排除'
        elif effective=='MERCHANT':
            if not sign or earliest-sign<=timedelta(days=22):merchant=total;exc=None
            else:exc='MERCHANT_REFUND_OVER_22_DAYS'
        elif effective=='NON_MERCHANT' and sign:non=total;exc=None
        else:exc='UNCLASSIFIED'
    return {'source_sheet':r.get('_source_sheet',r.get('_sheet','')),'source_row':r.get('_source_row',r.get('_row',0)),'channel':channel,'order_no':norm(r.get('渠道订单编号')),'mt_sku':norm(r.get('mtSku')),'valid_denominator':valid,'denominator':denominator,'merchant':merchant,'non_merchant':non,'successful_refund':total,'keyword':keyword,'exclusion':exc or 'METRIC_ELIGIBLE','amount_missing':qty is None or cost is None,'responsibility':effective,'earliest_success_initiated_at':earliest.isoformat() if earliest else '', 'paid_at':pay.isoformat() if pay else '', 'signed_at':sign.isoformat() if sign else ''}


FIELDS=['支付时间','采购渠道','渠道订单编号','mtSku','支付状态','订单状态','快递签收时间','订单商品实际补货数','采购成本/元','一级申请原因','退款状态','退款金额/元','退款时间']

def refund_identity(supplier_identity):
    return 'partner' if supplier_identity == 'partner' else 'link'


class RefundTotals:
    def __init__(self, has_p0):
        self.has_p0 = has_p0
        self.scope = defaultdict(lambda: [Decimal(0), Decimal(0)])
        self.suppliers = defaultdict(lambda: [Decimal(0), Decimal(0)])
        self.owners = defaultdict(lambda: [Decimal(0), Decimal(0)])
        self.non_merchant = Decimal(0)

    def add(self, row):
        merchant, denominator = (Decimal(row[field]) for field in ('merchant', 'denominator'))
        self.non_merchant += Decimal(row['non_merchant'])
        identity = row['identity']
        owner = row['owner']
        for flag in (False, True) if row['p0'] else (False,):
            supplier_key = (row['supplier'], row['supplier_no'], row['supplier_id'], owner, identity, flag)
            for totals in (
                self.scope['refund', flag], self.scope[identity, flag],
                self.suppliers[supplier_key], self.owners[owner, identity, flag],
            ):
                totals[0] += merchant
                totals[1] += denominator

    def summary(self):
        scope, suppliers, owners = self.scope, self.suppliers, self.owners
        def amounts(n,d):return dict(numerator=str(n),denominator=str(d),rate=float(n/d) if d else None)
        if self.has_p0:
            for bucket in (suppliers,owners):
                for k in list(bucket):
                    if not k[-1]:bucket[k[:-1]+(True,)]
        metrics=[]
        for flag in (False,True):
            for group,label in [('refund','商责售后退款率'),('partner','集采商商责售后退款率'),('link','网采链接商责售后退款率'),('pending','待匹配商责售后退款率')]:
                missing=flag and not self.has_p0
                metrics.append(dict(key=group+('_p0' if flag else ''),label=label,p0=flag,unit='rate',level=1 if group=='refund' else 2,parent=('refund'+('_p0' if flag else '')) if group!='refund' else None,dimension={},**(dict(numerator=None,denominator=None,rate=None) if missing else amounts(*scope[(group,flag)]))))
        supplier_rows=[dict(supplier=k[0],supplier_no=k[1],supplier_id=k[2],owner=k[3],identity=k[4],p0=k[5],**amounts(*v)) for k,v in sorted(suppliers.items())]
        owner_rows=[dict(owner=k[0],identity=k[1],p0=k[2],**amounts(*v)) for k,v in sorted(owners.items())]
        return dict(metrics=metrics, supplier_rows=supplier_rows, owner_rows=owner_rows)


def calculate_refund(inputs,output_dir,p0_skus=None,progress=None,*,reader=None):
    business=datetime.fromisoformat(inputs['business_date']).date()
    if inputs.get('p0_month') and inputs['p0_month']!=business.strftime('%Y-%m'):raise ValueError('P0月份必须等于原支付月')
    batch=business+timedelta(days=30)
    observation=datetime.fromisoformat(inputs['observation_date']).date()
    if observation<batch:raise ValueError('待观察：商责观察日期必须不早于支付日+30天')
    if inputs.get('batch_date') and inputs['batch_date']!=batch.isoformat():raise ValueError('业务批次必须为支付日+30天')
    output_dir=Path(output_dir).resolve();output_dir.mkdir(parents=True,exist_ok=True)
    files=[fingerprint(inputs['orders_path'],'orders')]
    mapping={'status':'待匹配','suppliers':{},'source_date':inputs.get('mapping_date')}
    if inputs.get('mapping_path'):
        if not inputs.get('mapping_date'):raise ValueError('映射必须注明mapping_date')
        mapping=load_mapping(inputs['mapping_path'],inputs['mapping_date'])
        files.append(fingerprint(inputs['mapping_path'],'mapping'))
    if inputs.get('srm_history_path'):
        apply_srm(mapping,inputs['srm_history_path'],business.isoformat())
        files.append(fingerprint(inputs['srm_history_path'],'srm_history'))
    counts=Counter();reasons=Counter();seen=set();p0=set(p0_skus or [])
    totals=RefundTotals(p0_skus is not None)
    path=output_dir/'refund_orders.parquet';writer=None;buffer=[];schema=None
    def flush():
        nonlocal writer,schema
        if not buffer:return
        table=pa.Table.from_pylist(buffer,schema=schema)
        if writer is None:schema=table.schema;writer=pq.ParquetWriter(path,schema,compression='zstd')
        writer.write_table(table);buffer.clear()
    try:
        for r in (reader or iter_rows)(inputs['orders_path'],required=FIELDS,optional=['供应商名称','供应商','退款单号','退款数量','退款诉求','二级申请原因']):
            counts['scanned_rows']+=1
            if counts['scanned_rows']%100000==0 and progress:progress(f'商责订单已扫描{counts["scanned_rows"]:,}行')
            pay=parse_time(r.get('支付时间'))
            if not pay or pay.date()!=business:continue
            counts['target_rows']+=1
            if norm(r.get('采购渠道')).upper()!=REFUND_CHANNEL:
                counts['excluded_channel_rows']+=1
                continue
            d=evaluate(r,business.isoformat());key=(d['channel'],d['order_no'],d['mt_sku'])
            if d['valid_denominator'] and d['amount_missing']:
                raise ValueError(f'有效考核记录金额缺失或不可解析，阻止发布：{d["source_sheet"]}/{d["source_row"]}')
            d.update({field:str(r.get(field,'') or '') for field in FIELDS})
            duplicate=key in seen;seen.add(key)
            d['selected']=not duplicate;d['selection_reason']='DUPLICATE_FIRST_ROW_CLAIM' if duplicate else 'FIRST_ROW_CLAIM'
            name=r.get('供应商名称') or r.get('供应商') or '待匹配';m=mapping['suppliers'].get(match_key(name),{})
            d.update(supplier=m.get('code') or m.get('supplier') or name,supplier_no=str(m.get('supplier_no') or ''),supplier_id=str(m.get('supplier_id') or ''),owner=m.get('owner','待匹配'),identity=refund_identity(m.get('identity')),p0=d['mt_sku'] in p0,business_date=business.isoformat(),batch_date=batch.isoformat(),observation_date=observation.isoformat())
            if duplicate:counts['duplicate_rows']+=1
            else:
                counts['unique_business_keys']+=1;counts['valid_denominator_records']+=d['valid_denominator'];reasons[d['exclusion']]+=1
                totals.add(d)
            for k in ('denominator','merchant','non_merchant','successful_refund'):d[k]=str(d[k])
            buffer.append(d)
            if len(buffer)>=10000:flush()
        flush()
    finally:
        if writer:writer.close()
    if writer is None:
        pq.write_table(pa.table({'business_date':pa.array([],type=pa.string())}),path)
    return dict(business_date=business.isoformat(),**totals.summary(),details={'refund_orders':str(path)},mapping=mapping,provenance=dict(engine_version=REFUND_ENGINE_VERSION,channels=[REFUND_CHANNEL],engine_sources=[fingerprint(Path(__file__).with_name(name),'engine_source') for name in ('refund.py','shortage.py','xlsx_reader.py','inputs.py')],result_kind='新口径历史补算候选，非原业务日发布结果',files=files,batch_date=batch.isoformat(),payment_date=business.isoformat(),observation_date=observation.isoformat(),p0_month=business.strftime('%Y-%m'),p0_status='待清单' if p0_skus is None else '已提供',counts=dict(counts),exclusion_counts=dict(reasons),non_merchant_amount=str(totals.non_merchant),scope='仅1688；按SRM业务日匹配集采商，其余订单归网采链接',published=False,calculated_at=datetime.now(timezone.utc).isoformat()))

