"""月订单单次扫描分区；日分区只读原行，不改变各订单指标公式。"""
from contextlib import closing
from datetime import date
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from .storage import encode
from .inputs import fingerprint
from .source_files import LOCAL_PURCHASE_CHANNELS,source_headers
from .xlsx_reader import iter_rows
from .timeliness import parse_time
from .refund import MERCHANT, REFUND_CHANNEL, parse_time as refund_time
from .monthly_shortage import _take_lock,_release_lock

VERSION='monthly-order-source-20261125.1'
FORMAT='supply-monthly-order-view-v1'

def _invalid_date_metrics(row,date_field):
    ch=str(row.get('采购渠道','')).strip().upper();sku=str(row.get('mtSku','')).strip()
    payment=str(row.get('支付状态','')).strip();status=str(row.get('订单状态','')).strip()
    if not sku:return []
    if date_field=='下单时间':return ['procurement'] if ch in LOCAL_PURCHASE_CHANNELS and status in {'下单待发货','未款已发货'} else []
    if ch not in {'1688','PDD'}:return []
    affected=[]
    if payment=='先款已支付':
        if status and not any(x in status for x in ('取消','退款')):affected.append('timeliness')
        if row.get('渠道订单编号') and '取消' not in status and status not in {'全额退款','整单全额退款'}:affected.append('procurement')
    if ch==REFUND_CHANNEL and payment not in {'未支付','全额退款'} and not (payment=='先款已支付' and status in {'待分享','手动取消订单'}):
        if refund_time(row.get('快递签收时间')) or any(x in str(row.get('一级申请原因','')) for x in MERCHANT):affected.append('refund')
    return affected

def _rows_hash(c):
    digest=sha256()
    for row in c.execute('SELECT business,ordinal,payload FROM order_rows ORDER BY ordinal'):
        digest.update(encode(list(row)).encode());digest.update(b'\n')
    for row in c.execute('SELECT reason,payload FROM unassigned ORDER BY rowid'):
        digest.update(encode(list(row)).encode());digest.update(b'\n')
    return digest.hexdigest()

def _certified(meta):
    body={k:v for k,v in meta.items() if k!='certificate_sha256'}
    if meta.get('certificate_sha256')!=sha256(encode(body).encode()).hexdigest():raise ValueError('月订单分区证书或汇总元数据已变化')

def partition_orders(source,output,start,end,date_field,progress=None,*,engine_sources=None):
    first,last=date.fromisoformat(start),date.fromisoformat(end)
    if not 0<=(last-first).days<62 or date_field not in ('支付时间','下单时间'):raise ValueError('月订单分区范围或日期字段无效')
    source_record=fingerprint(source,'orders')
    headers=source_headers(source,[date_field])
    engine_files=engine_sources if engine_sources is not None else [fingerprint(Path(__file__).with_name(n),'engine') for n in ('monthly_order_source.py','timeliness.py','refund.py','inputs.py','xlsx_reader.py','source_files.py')]
    spec=dict(start=start,end=end,date_field=date_field,source=source_record,headers=headers,version=VERSION,
              engine_sources=sorted((dict(name=Path(r['path']).name,sha256=r['sha256']) for r in engine_files),key=lambda r:r['name']))
    signature=sha256(encode(spec).encode()).hexdigest()
    output=Path(output).resolve();output.parent.mkdir(parents=True,exist_ok=True)
    if output.exists():
        with closing(sqlite3.connect(output.as_uri()+'?mode=ro',uri=True)) as c:
            meta=json.loads(c.execute('SELECT payload FROM metadata').fetchone()[0])
            _certified(meta)
            if meta['signature']!=signature or _rows_hash(c)!=meta['content_sha256']:raise ValueError('已有分区来源或内容不一致，须另存版本')
        return {**meta,'database':fingerprint(output,'monthly_partition'),'reused':True}
    handle=_take_lock(output);temp=None
    try:
        if output.exists():raise ValueError('分区已经由其他任务发布，请重新查询')
        with NamedTemporaryFile(suffix='.sqlite3',dir=output.parent,delete=False) as f:temp=Path(f.name)
        selected=outside=invalid=0;invalid_metrics={};invalid_examples=[]
        with closing(sqlite3.connect(temp)) as c,c:
            c.executescript('''CREATE TABLE order_rows(business TEXT NOT NULL,ordinal INTEGER PRIMARY KEY,payload TEXT NOT NULL);
                CREATE INDEX by_business ON order_rows(business,ordinal);CREATE TABLE unassigned(reason TEXT,payload TEXT);
                CREATE TABLE metadata(payload TEXT);
                CREATE TABLE payment_dates(channel TEXT,order_no TEXT,sku TEXT,business TEXT,PRIMARY KEY(channel,order_no,sku,business));''')
            scanned=0
            for row in iter_rows(source,required=[date_field],optional=headers):
                scanned+=1
                if progress and scanned%100000==0:progress('月订单分区已扫描'+str(scanned)+'行')
                parsed=parse_time(row.get(date_field))
                if parsed is None:
                    invalid+=1;c.execute('INSERT INTO unassigned VALUES (?,?)',('日期不可解析',encode(row)))
                    affected=_invalid_date_metrics(row,date_field)
                    for metric in affected:invalid_metrics[metric]=invalid_metrics.get(metric,0)+1
                    if affected and len(invalid_examples)<1000:invalid_examples.append(dict(metrics=affected,row=row))
                    continue
                business=parsed.date()
                channel=str(row.get('采购渠道','')).strip().upper();order=str(row.get('渠道订单编号','')).strip();sku=str(row.get('mtSku','')).strip()
                if date_field=='支付时间' and channel in ('1688','PDD') and order and sku:
                    c.execute('INSERT OR IGNORE INTO payment_dates VALUES (?,?,?,?)',(channel,order,sku,business.isoformat()))
                if not first<=business<=last:outside+=1;continue
                c.execute('INSERT INTO order_rows VALUES (?,?,?)',(business.isoformat(),scanned,encode(row)));selected+=1
            records=[source_record]+source_record.get('sources',[])
            for record in records:
                stat=Path(record['path']).stat()
                if (stat.st_size,stat.st_mtime_ns)!=(record['size'],record['mtime_ns']):raise ValueError('月分区读取期间订单源变化')
            conflicts=[];conflict_count=0;conflicts_by_channel={}
            for channel,order,sku in c.execute('SELECT channel,order_no,sku FROM payment_dates GROUP BY channel,order_no,sku HAVING COUNT(*)>1 AND MAX(business>=? AND business<=?)=1',(start,end)):
                conflict_count+=1
                conflicts_by_channel[channel]=conflicts_by_channel.get(channel,0)+1
                if len(conflicts)<1000:
                    days=[r[0] for r in c.execute('SELECT business FROM payment_dates WHERE channel=? AND order_no=? AND sku=? ORDER BY business',(channel,order,sku))]
                    conflicts.append(dict(channel=channel,order_no=order,sku=sku,business_days=days))
            meta={**spec,'engine_files':engine_files,'signature':signature,'selected_rows':selected,'outside_rows':outside,'invalid_date_rows':invalid,
                  'payment_date_conflict_count':conflict_count,'payment_date_conflicts':conflicts,
                  'payment_date_conflicts_by_channel':conflicts_by_channel,
                  'invalid_date_metric_counts':invalid_metrics,'invalid_date_examples':invalid_examples,
                  'scanned_rows':scanned,'content_sha256':_rows_hash(c)}
            meta['certificate_sha256']=sha256(encode(meta).encode()).hexdigest()
            c.execute('INSERT INTO metadata VALUES (?)',(encode(meta),))
        temp.replace(output);temp=None
        return {**meta,'database':fingerprint(output,'monthly_partition'),'reused':False}
    finally:
        if temp is not None:temp.unlink(missing_ok=True)
        _release_lock(handle)

def make_view(partition,business,target):
    chosen=date.fromisoformat(business)
    if not date.fromisoformat(partition['start'])<=chosen<=date.fromisoformat(partition['end']):raise ValueError('业务日期不属于已准备分区')
    value=dict(format=FORMAT,database=partition['database'],signature=partition['signature'],
               business_date=business,headers=partition['headers'],date_field=partition['date_field'],start=partition['start'],end=partition['end'],version=VERSION)
    target=Path(target).resolve();target.parent.mkdir(parents=True,exist_ok=True)
    if target.exists():
        if json.loads(target.read_text(encoding='utf-8'))!=value:raise ValueError('已有日视图不可覆盖，请另存版本')
    else:
        with NamedTemporaryFile(suffix='.json',dir=target.parent,delete=False) as f:temp=Path(f.name)
        try:temp.write_text(encode(value),encoding='utf-8');temp.replace(target)
        finally:temp.unlink(missing_ok=True)
    return target

@lru_cache(maxsize=32)
def _validated_database(path,size,mtime_ns,expected_hash,signature):
    actual=fingerprint(path,'monthly_partition')
    if (actual['size'],actual['mtime_ns'],actual['sha256'])!=(size,mtime_ns,expected_hash):raise ValueError('月订单分区文件指纹已变化')
    with closing(sqlite3.connect(Path(path).as_uri()+'?mode=ro',uri=True)) as c:
        meta=json.loads(c.execute('SELECT payload FROM metadata').fetchone()[0])
        _certified(meta)
        if meta['signature']!=signature:raise ValueError('分区来源签名不匹配')
    return meta

def read_view(path):
    view=json.loads(Path(path).read_text(encoding='utf-8'))
    if view.get('format')!=FORMAT or view.get('version')!=VERSION:raise ValueError('不是已支持的月订单日分区视图')
    record=view['database'];db=Path(record['path']).resolve();stat=db.stat()
    if (stat.st_size,stat.st_mtime_ns)!=(record['size'],record['mtime_ns']):raise ValueError('月订单分区文件已经变化')
    meta=_validated_database(str(db),stat.st_size,stat.st_mtime_ns,record['sha256'],view['signature'])
    if any(view.get(k)!=meta[k] for k in ('headers','date_field','start','end')):raise ValueError('日视图字段或范围与原分区不一致')
    business=date.fromisoformat(view['business_date'])
    if not date.fromisoformat(meta['start'])<=business<=date.fromisoformat(meta['end']):raise ValueError('日视图日期超出原分区')
    view['database']={**record,'path':str(db)}
    return view

def view_headers(path,required=()):
    view=read_view(path)
    if not set(required)<=set(view['headers']):raise ValueError('月订单分区缺少必要字段')
    return view['headers']

def view_rows(path,required=(),optional=(),sheets=None,skip=(),first=False):
    view=read_view(path)
    if not set(required)<=set(view['headers']):raise ValueError('月订单分区缺少必要字段')
    selected=set(required)|set(optional)
    with closing(sqlite3.connect(Path(view['database']['path']).as_uri()+'?mode=ro',uri=True)) as c:
        for row in c.execute('SELECT payload FROM order_rows WHERE business=? ORDER BY ordinal',(view['business_date'],)):
            raw=json.loads(row[0]);name=raw.get('_source_sheet','')
            if sheets is not None and name not in sheets or any(x in name for x in skip):continue
            yield {**{k:raw.get(k,'') for k in selected if k in view['headers']},
                   **{k:v for k,v in raw.items() if k.startswith('_source_')}}
