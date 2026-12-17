"""来源选择与固定双源清单；合并时保留新组全部行及旧源独有组合。"""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

FORMAT='supply-dashboard-merged-xlsx-v1'
LOCAL_PURCHASE_CHANNELS=('XIANXIA','本地线下')


def select_orders(objects, day, target, role):
    day=date.fromisoformat(day);target=date.fromisoformat(target)
    folder=f'{day:%Y%m}/{day:%d}/order/export/file/'
    prefix='渠道下单时间订单详情' if role=='local' else '支付时间订单详情'
    pattern=re.compile(r'^(新)?'+prefix+r'(20\d{6})-(20\d{6})\.xlsx$')
    old=[];new={}
    for item in objects:
        key=item['key'];match=pattern.fullmatch(Path(key).name)
        if not match or folder not in key:continue
        start=date.fromisoformat(match[2][:4]+'-'+match[2][4:6]+'-'+match[2][6:])
        end=date.fromisoformat(match[3][:4]+'-'+match[3][4:6]+'-'+match[3][6:])
        if not start<=target<=end or (role=='local' and (start!=target or end!=target)):continue
        if '/procurementV2Excel/' in key:new[(start,end)]=item
        elif '/primateExcel/' in key:old.append(((end-start).days,start,end,item))
    if not old:raise FileNotFoundError('等待该观察日新旧订单源：未找到指定业务日期的原订单文件')
    _,start,end,item=min(old,key=lambda x:(x[0],x[1],x[3]['key']))
    if (start,end) not in new:raise FileNotFoundError('等待新旧订单源齐全：新订单缺少同观察日、同日期区间文件')
    return item,new[(start,end)]


def read_manifest(path):
    path=Path(path)
    if path.suffix.lower()!='.json':return None
    obj=json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(obj,dict) or obj.get('format')!=FORMAT:return None
    if len(obj.get('sources',[]))!=2 or not obj.get('keys'):raise ValueError('合并来源清单不完整')
    return obj


def source_headers(path, required=()):
    from .xlsx_reader import WorkbookRows,NS
    from lxml import etree
    manifest=read_manifest(path)
    if manifest:return manifest['headers']
    with WorkbookRows(path) as wb:
        selected=None
        for _,name in wb.sheets:
            with wb.zip.open(name) as stream:
                for _,row in etree.iterparse(stream,events=('end',),tag=NS+'row'):
                    h=[wb.cell(c) for c in row];break
                else:continue
            if not set(required)<=set(h):continue
            if selected is None:selected=h
            elif set(h)!=set(selected):raise ValueError('来源各工作表字段不一致')
        if selected is None:raise ValueError('来源缺少所需字段：'+str(list(required)))
        return selected


def write_merged_manifest(old, new, target, keys, unique=False, evidence=None, eligible_channels=None):
    from .inputs import fingerprint
    from .xlsx_reader import iter_rows
    h=source_headers(old,keys);new_h=source_headers(new,keys)
    if len(h)!=len(set(h)) or set(h)!=set(new_h):raise ValueError('新旧来源字段不一致或重名')
    records=[]
    for role,path in (('旧',old),('新',new)):
        seen=set()
        if unique or role=='新':
            for row in iter_rows(path,required=keys,optional=['支付状态','采购渠道']):
                key=tuple(row[k] for k in keys)
                if not all(key):
                    # 渠道下单源含其他渠道；保留原行交给引擎过滤，不能让无关网采行阻断地采。
                    if eligible_channels and row.get('采购渠道','').strip().upper() not in eligible_channels:continue
                    if not unique and '渠道订单编号' in keys and (not row.get('mtSku') or row.get('支付状态')=='未支付'):continue
                    raise ValueError(role+'来源合并键存在空值')
                if unique and key in seen:raise ValueError(role+'计划ID重复，无法整条合并')
                if unique:seen.add(key)
        records.append(fingerprint(path,role))
    data=dict(format=FORMAT,keys=keys,headers=h,unique=unique,sources=records,evidence=evidence or [],
              eligible_channels=eligible_channels,
              rule='相同键采用新源整组全部行，旧源只保留新源不存在的组合')
    target=Path(target);target.parent.mkdir(parents=True,exist_ok=True)
    temp=target.with_name(target.name+'.'+uuid4().hex+'.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');temp.replace(target)
    return target


def iter_merged_rows(path, **kwargs):
    from .xlsx_reader import iter_rows
    from .inputs import fingerprint
    obj=read_manifest(path);old,new=obj['sources'];checks=[]
    for item in obj['sources']:
        actual=fingerprint(item['path'],item['role'])
        if actual['sha256']!=item['sha256']:raise ValueError('合并来源指纹已变化，禁止发布结果')
        checks.append(actual)
    keys=obj['keys'];identities={tuple(row[k] for k in keys) for row in iter_rows(new['path'],required=keys) if all(row[k] for k in keys)}
    required=list(dict.fromkeys([*kwargs.get('required',()),*keys]));options={**kwargs,'required':required}
    options.pop('first',None)
    try:
        for item in (new,old):
            for row in iter_rows(item['path'],**options):
                if item is old and tuple(row[k] for k in keys) in identities:continue
                row['_source_file']=item['path'];row['_source_sheet']=item['role']+'源 / '+row['_source_sheet']
                yield row
    finally:
        for item in checks:
            st=Path(item['path']).stat()
            if (st.st_size,st.st_mtime_ns)!=(item['size'],item['mtime_ns']):raise ValueError('计算期间合并来源指纹变化')
