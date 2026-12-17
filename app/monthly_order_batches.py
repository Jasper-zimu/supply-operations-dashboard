"""独立月订单固定观察批次：同日、同范围双源，保留真实对象及文件指纹。"""
from datetime import date,datetime,timedelta,timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .assessment_data import month_bounds
from .automation import shanghai_clock
from .inputs import fingerprint
from .storage import encode
from .source_files import write_merged_manifest
from .refund import REFUND_CHANNEL

VERSION='monthly-order-batch-20261102.1'

def business_window(month,role):
    first,last,following=month_bounds(month)
    if role not in ('payment','local','refund'):raise ValueError('月订单来源角色无效')
    return (first-timedelta(days=30),last-timedelta(days=30)) if role=='refund' else (first,last)

def _window(record,kind,observation,role):
    source='primateExcel' if kind=='old' else 'procurementV2Excel'
    folder=f'env/prod/{source}/{observation:%Y%m}/{observation:%d}/order/export/file/'
    key=record['key']
    if not key.startswith(folder):raise ValueError('新旧订单观察日或来源目录不一致')
    prefix='渠道下单时间' if role=='local' else '支付时间'
    pattern=r'^'+('新' if kind=='new' else '')+prefix+r'订单详情(20\d{6})-(20\d{6})\.xlsx$'
    match=re.fullmatch(pattern,Path(key).name)
    if not match:raise ValueError('月订单来源文件名与日期依据不匹配')
    if 'last_modified' not in record:raise ValueError('月订单来源缺少真实上传时点')
    actual=datetime.fromtimestamp(record['last_modified'],timezone.utc).astimezone(timezone(timedelta(hours=8))).date()
    if actual!=observation:raise ValueError('订单实际上传时点不属于约定观察日，不能冒充该日批次')
    return datetime.strptime(match[1],'%Y%m%d').date(),datetime.strptime(match[2],'%Y%m%d').date()

def freeze_batch(month,role,old,new,folder,*,observation,today=None,review=False):
    first,last,following=month_bounds(month);observed=date.fromisoformat(observation)
    current=date.fromisoformat(today) if today else shanghai_clock().date()
    allowed={following+timedelta(days=2)} if role=='refund' else {following+timedelta(days=6),following+timedelta(days=9)}
    if current<observed or (observed<following+timedelta(days=2) if review else observed not in allowed):raise ValueError('尚未达到约定月订单观察日，或复核来源尚未成熟')
    start,end=business_window(month,role)
    a,b=_window(old,'old',observed,role),_window(new,'new',observed,role)
    if a!=b:raise ValueError('新旧月订单业务日期区间不一致')
    if a[0]>start or a[1]<end:raise ValueError('月订单文件未完整覆盖所需业务日期')
    normalized=[]
    for record in (old,new):
        actual=fingerprint(record['path'],'monthly_orders')
        if actual['sha256']!=record['sha256'] or actual['size']!=record['size']:raise ValueError('月订单原文件指纹与下载回执不一致')
        normalized.append({k:record[k] for k in ('path','key','etag','size','sha256','last_modified')})
    spec=dict(month=month,role=role,observation=observation,sources=normalized,version=VERSION)
    if review:spec['review_only']=True
    identity=sha256(encode(spec).encode()).hexdigest()
    folder=Path(folder).resolve()/identity;folder.mkdir(parents=True,exist_ok=True)
    receipt=folder/'批次.json'
    if receipt.exists():
        saved=json.loads(receipt.read_text(encoding='utf-8'))
        if fingerprint(saved['manifest_path'],'manifest')['sha256']!=saved['manifest_sha256']:raise ValueError('冻结月批次清单已变化')
        return saved
    manifest=folder/'新旧订单合并.json'
    # 来源均已校验；沿用既有整组新优先规则，不把新源重复行压成单行。
    write_merged_manifest(old['path'],new['path'],manifest,['渠道订单编号','mtSku'],evidence=normalized,
                          eligible_channels=[REFUND_CHANNEL] if role=='refund' else None)
    data=dict(id=identity,month=month,role=role,observation_date=observation,
              business_start=start.isoformat(),business_end=end.isoformat(),file_start=a[0].isoformat(),file_end=a[1].isoformat(),
              manifest_path=str(manifest),manifest_sha256=fingerprint(manifest,'manifest')['sha256'],sources=normalized,
              engine_version=VERSION,status='已锁定源批次',can_publish=False)
    if review:data.update(review_only=True,status='真实观察日复核批次，不能直接正式核准')
    with NamedTemporaryFile(suffix='.json',dir=folder,delete=False) as f:temp=Path(f.name)
    try:temp.write_text(encode(data),encoding='utf-8');temp.replace(receipt)
    finally:temp.unlink(missing_ok=True)
    return data

def select_batch_objects(objects,month,role,observation):
    observed=date.fromisoformat(observation);start,end=business_window(month,role)
    old=[];new={}
    for item in objects:
        kind='new' if '/procurementV2Excel/' in item['key'] else 'old'
        try:window=_window(item,kind,observed,role)
        except ValueError:continue
        if not window[0]<=start<=end<=window[1]:continue
        if kind=='new':new[window]=item
        else:old.append((window,item))
    pairs=[(item,new[window]) for window,item in old if window in new]
    if not pairs:raise FileNotFoundError('等待同观察日、同业务区间且完整覆盖月范围的新旧订单；不降级旧快照或单源')
    return min(pairs,key=lambda pair:(max(r['last_modified'] for r in pair),pair[0]['key'],pair[1]['key']))
