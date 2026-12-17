"""订单SKU时效核算，正式日产出与显式历史口径分别留版。"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import json
import time
import tempfile
import pyarrow as pa
import pyarrow.parquet as pq
from .inputs import fingerprint
from .xlsx_reader import iter_rows
from .shortage import load_mapping, apply_srm, match_key, supplier_identifiers

ALLOW={'待分享','待支付','下单待发货','等待卖家发货','免拼成功，待发货','拼单成功，待发货'}
SHIPPING_DAILY_PAYMENT_START = '2026-11-17'
SHIPPING_DAILY_BASIS = 'shipping48h_daily'
SHIPPING_DAILY_ENGINE_VERSION = 'timeliness-shipping48h-daily-20261201.1'
PICKUP_RULE_VERSION='pickup48h-20261118.2'
CATEGORY_PICKUP_RULE_VERSION='pickup48h-20261120.1'
CATEGORY_SHIPPING_START=date(2026,11,20)
SHIPPING_CATEGORIES=frozenset(('雪糕/冰淇淋/食用冰','速冻食品','乳品'))
FIELDS=['supplier','owner','identity','supplier_no','supplier_id','supplier_code','mtSku','采购渠道','渠道订单编号','支付时间','发货时间','揽收时间','订单状态','备注状态','过滤原因','原行JSON','_source_sheet','选行依据','一级类目','时效依据']
SHIPPING_DETAIL_COLUMNS = ('发货判定时间', 'SKU净实付金额', '金额状态', '金额依据')
SCHEMA=pa.schema([(k,pa.string()) for k in FIELDS]+[('p0',pa.bool_()),('_source_row',pa.int64())])
SHIPPING_SCHEMA = SCHEMA
for column in SHIPPING_DETAIL_COLUMNS:
    SHIPPING_SCHEMA = SHIPPING_SCHEMA.append(pa.field(column, pa.string()))


def daily_assessment_basis(business_date):
    return SHIPPING_DAILY_BASIS if business_date >= SHIPPING_DAILY_PAYMENT_START else 'pickup48h'


def confirmed_daily_shipping(data):
    provenance = data.get('provenance', {})
    return (provenance.get('timeliness_basis') == SHIPPING_DAILY_BASIS
            and provenance.get('engine_version') == SHIPPING_DAILY_ENGINE_VERSION)


def daily_order_rule_sql(alias=''):
    # 只优先选择批准日期的对应观察日发货结果。
    return (f"{alias}metric='timeliness' AND {alias}business_date>=? AND {alias}rule_version=? "
            f"AND json_extract({alias}data,'$.provenance.observation_date')=date({alias}business_date,'+3 days')")


DAILY_ORDER_RULE_PARAMS = (SHIPPING_DAILY_PAYMENT_START, SHIPPING_DAILY_ENGINE_VERSION)

def select_daily_timeliness(data, folder, result_id):
    business = data.get('business_date') or data.get('provenance', {}).get('business_date')
    if business and daily_assessment_basis(business) == SHIPPING_DAILY_BASIS:
        if confirmed_daily_shipping(data):
            return data
        provenance = dict(data.get('provenance', {}), shipping_status='待重算', pickup_status='待重算',
                          timeliness_basis=None)
        return dict(data, metrics=[], supplier_rows=[], owner_rows=[], details={}, provenance=provenance)
    from .pickup_history import apply_pickup_supplement
    return apply_pickup_supplement(data, folder, result_id)


def category_assessment_date(business_date):
    assessment=date.fromisoformat(business_date)+timedelta(days=3)
    return assessment if assessment>=CATEGORY_SHIPPING_START else None


def load_sku_categories(master_path):
    categories=defaultdict(set)
    for row in iter_rows(master_path,required=['SKU编码','美团闪购渠道一级类目'],sheets=['master-item'],first=True):
        sku=row['SKU编码'].strip();category=row['美团闪购渠道一级类目'].strip()
        if sku and category:categories[sku].add(category)
    if not categories:raise ValueError('商品主档未提供有效的SKU一级类目')
    return categories


def parse_time(value):
    text=str(value or '').strip()
    if not text:return None
    try:return datetime.fromisoformat(text.replace('/','-').replace('Z','+00:00')).replace(tzinfo=None)
    except ValueError:
        try:return datetime(1899,12,30)+timedelta(days=float(text))
        except (ValueError,OverflowError):return None


class Writer:
    def __init__(self,path,shipping=False):
        self.schema=SHIPPING_SCHEMA if shipping else SCHEMA
        self.writer=pq.ParquetWriter(path,self.schema,compression='zstd');self.buffer=[]
    def add(self,row):
        self.buffer.append({**{k:str(row.get(k,'') or '') for k in self.schema.names if k not in ('p0','_source_row')},'p0':bool(row.get('p0')),'_source_row':row['_source_row']})
        if len(self.buffer)>=10000:self.flush()
    def flush(self):
        if self.buffer:self.writer.write_table(pa.Table.from_pylist(self.buffer,schema=self.schema));self.buffer=[]
    def close(self):self.flush();self.writer.close()


def shipping_assessment_status(payment_time,shipping_time):
    """月考核现行48H发货：揽收、单号及订单状态不替代发货时间。"""
    pay=parse_time(payment_time);ship=parse_time(shipping_time)
    if pay is None:raise ValueError('支付时间无效，无法计算48H发货')
    return '延迟未发' if ship is None else '准时发货' if (ship-pay).total_seconds()<=172800 else '超时发货'


def _valid_shipping_event(row, field, pay, reference):
    event = parse_time(row.get(field))
    return event if event is not None and pay <= event <= reference else None


def daily_shipping_status(row, pay, reference):
    # 使用专用机器人原发货判定及缺发货时的物流凭证。
    shipping = _valid_shipping_event(row, '发货时间', pay, reference)
    pickup = _valid_shipping_event(row, '揽收时间', pay, reference)
    event = shipping or pickup
    threshold = pay + timedelta(hours=48)
    if event and event > threshold and (pickup is None or pickup > threshold):
        return '超时发货', event
    in_transit = (str(row.get('物流单号') or '').strip().lower() not in ('','nan')
                  or _valid_shipping_event(row, '快递签收时间', pay, reference)
                  or _valid_shipping_event(row, '门店收货时间', pay, reference))
    if (event is None and reference > threshold and not in_transit
            and row['订单状态'].strip() in ALLOW - {'待分享', '待支付'}):
        return '延迟未发', None
    return '准时发货', min(event, pickup) if event and pickup else event


def calculate_timeliness(inputs,output_dir,p0_skus=None,progress=None,*,reader=None,header_reader=None,assessment=False,assessment_basis='pickup48h'):
    """默认48小时有效揽收；历史发货和旧日报须显式指定口径。"""
    if assessment_basis not in ('pickup48h','shipping48h','legacy_daily',SHIPPING_DAILY_BASIS):
        raise ValueError('未知时效考核口径')
    if assessment_basis=='shipping48h' and not assessment:
        raise ValueError('历史shipping48h口径须指定assessment=True')
    pickup_basis=assessment_basis=='pickup48h'
    shipping_basis=assessment_basis=='shipping48h' and assessment
    daily_shipping=assessment_basis==SHIPPING_DAILY_BASIS
    uses_full_order=pickup_basis or daily_shipping
    started=time.monotonic();business=date.fromisoformat(inputs['business_date'])
    observation=date.fromisoformat(inputs['observation_date'])
    if observation<business+timedelta(days=3):raise ValueError('待观察：观察日期必须达到支付日+3')
    if inputs.get('p0_month') and inputs['p0_month']!=business.strftime('%Y-%m'):raise ValueError('P0月份与支付月份不一致')
    date.fromisoformat(inputs['mapping_date'])
    reference=datetime.combine(observation if uses_full_order else business+timedelta(days=3),datetime.max.time()).replace(microsecond=0)
    output_dir=Path(output_dir).resolve();output_dir.mkdir(parents=True,exist_ok=True)
    files=[fingerprint(inputs[k+'_path'],k) for k in ('orders','mapping')]
    category_day=category_assessment_date(inputs['business_date']) if pickup_basis else None
    categories={}
    if category_day:
        if not inputs.get('category_master_path'):raise ValueError('缺少考核日商品主档，无法匹配SKU一级类目')
        if inputs.get('category_master_date')!=category_day.isoformat():raise ValueError('商品主档日期必须为支付日加3天')
        files.append(fingerprint(inputs['category_master_path'],'category_master'))
        categories=load_sku_categories(inputs['category_master_path'])
    mapping=load_mapping(inputs['mapping_path'],inputs['mapping_date'])
    if inputs.get('srm_history_path'):
        files.append(fingerprint(inputs['srm_history_path'],'srm_history'));apply_srm(mapping,inputs['srm_history_path'],inputs['business_date'])
    p0={str(s).strip() for s in p0_skus or []}
    # 只读取表头以固定全部原始列，实际数据仍由XML流式读取器逐行处理。
    from .source_files import source_headers
    headers=(header_reader or source_headers)(inputs['orders_path'],['渠道订单编号'])
    lookup={v.lower():v for v in headers}
    required=['mtsku','支付时间','采购渠道','支付状态','订单状态','供应商名称','渠道订单编号', '揽收时间' if pickup_basis else '发货时间']
    if category_day:required.append('发货时间')
    missing=[v for v in required if v not in lookup]
    if missing:raise ValueError('订单缺少必需字段：'+ '、'.join(missing))
    counts=Counter();winners={};assessment_notes=[]
    paths={role:str(output_dir/(role+'.parquet')) for role in ('timeliness_orders','timeliness_excluded')}
    writers={k:Writer(v,daily_shipping) for k,v in paths.items()}
    def enrich(raw):
        r=dict(raw);r['原行JSON']=json.dumps(raw,ensure_ascii=False)
        for canonical in required:r['mtSku' if canonical=='mtsku' else canonical]=raw[lookup[canonical]]
        r['采购渠道']=r['采购渠道'].strip().upper();r['mtSku']=r['mtSku'].strip()
        if uses_full_order:r['渠道订单编号']=r['渠道订单编号'].strip()
        r.setdefault('发货时间','')
        m=mapping['suppliers'].get(match_key(r['供应商名称']))
        r.update(supplier=(m.get('code') or m['supplier']) if m else r['供应商名称'],owner=m['owner'] if m else '待匹配',identity=m['identity'] if m else 'pending',supplier_no=m.get('supplier_no','') if m else '',supplier_id=str(m.get('supplier_id') or '') if m else '',p0=r['mtSku'] in p0)
        r['supplier_code']=r['supplier_no'];return r
    # 临时顺序缓冲保留目标日原行；完整退款/取消集合建立后再选行。
    # 不额外读取源文件，且不把所有原始副本常驻内存。
    pending=tempfile.TemporaryFile(mode='w+',encoding='utf-8') if uses_full_order else None
    excluded_orders=set()
    def valid_event(r):
        field='发货时间' if r.get('时效依据')=='48H发货' else '揽收时间'
        pay=parse_time(r['支付时间']);event=parse_time(r.get(field))
        return event if event is not None and pay<=event<=reference else None
    def select(r):
        counts['联筛有效行数']+=1;key=(r['采购渠道'],r['渠道订单编号'],r['mtSku'])
        if category_day:
            matched=categories.get(r['mtSku'],set())
            exception=bool(matched & SHIPPING_CATEGORIES)
            if exception and matched-SHIPPING_CATEGORIES:
                raise ValueError(f"订单SKU {r['mtSku']} 的一级类目存在发货与揽收规则冲突：{'、'.join(sorted(matched))}")
            r['一级类目']='、'.join(sorted(matched))
            r['时效依据']='48H发货' if exception else '48H揽收'
        old=winners.get(key)
        selected_time=(valid_event(r) if pickup_basis
                       else _valid_shipping_event(r, '发货时间', parse_time(r['支付时间']), reference)
                       if daily_shipping else parse_time(r['发货时间']))
        event_label='有效发货' if daily_shipping or r.get('时效依据')=='48H发货' else '有效揽收' if pickup_basis else '可解析发货'
        if old is not None:
            counts['重复副本行数']+=1
            old_time=(valid_event(old) if pickup_basis
                      else _valid_shipping_event(old, '发货时间', parse_time(old['支付时间']), reference)
                      if daily_shipping else parse_time(old['发货时间']))
            if (selected_time or datetime.max)>=(old_time or datetime.max):
                r['过滤原因']=f'重复副本：最早{event_label}优先，同值源行优先'
                writers['timeliness_excluded'].add(r);return
            old['过滤原因']=f'重复副本：存在更早{event_label}'
            writers['timeliness_excluded'].add(old)
        winners[key]=r
    def exclude(r,reason):
        counts[reason]+=1
        if reason!='非目标支付日':
            r['过滤原因']=reason;writers['timeliness_excluded'].add(r)
    try:
        for raw in (reader or iter_rows)(inputs['orders_path'],required=[lookup[v] for v in required],optional=headers):
            counts['源行数']+=1
            if progress and counts['源行数']%100000==0:progress(f'订单时效已扫描{counts["源行数"]:,}行')
            r=enrich(raw);pay=parse_time(r['支付时间'])
            reason='SKU为空' if not r['mtSku'] else '订单编号为空' if uses_full_order and not r['渠道订单编号'] else '支付时间无效' if pay is None else '非目标支付日' if pay.date()!=business else '渠道排除' if r['采购渠道'] not in ('1688','PDD') else ''
            if reason:
                exclude(r,reason);continue
            if uses_full_order:
                key=(r['采购渠道'],r['渠道订单编号'],r['mtSku'])
                order_status=r['订单状态'].strip();pay_status=r['支付状态'].strip()
                if any(x in order_status for x in ('取消','全额退款','待支付','待分享')) or any(x in pay_status for x in ('全额退款','未支付','待支付')):
                    excluded_orders.add(key[:2])
                pending.write(json.dumps(r,ensure_ascii=False)+'\n')
                continue
            reason='支付状态排除' if r['支付状态'].strip()!='先款已支付' else '订单状态排除' if not r['订单状态'].strip() or any(x in r['订单状态'] for x in ('取消','退款')) else ''
            if reason:exclude(r,reason);continue
            select(r)
        if uses_full_order:
            pending.seek(0)
            for line in pending:
                r=json.loads(line);key=(r['采购渠道'],r['渠道订单编号'],r['mtSku'])
                reason='整单状态排除' if key[:2] in excluded_orders else '支付状态排除' if pickup_basis and r['支付状态'].strip()!='先款已支付' else ''
                if reason:exclude(r,reason);continue
                select(r)
        if daily_shipping:
            from .shipping_payment import late_key, calculate_late_paid
            late_keys = set()
            for r in winners.values():
                status, event = daily_shipping_status(r, parse_time(r['支付时间']), reference)
                r.update(备注状态=status, 时效依据='48H发货', 发货判定时间=event.isoformat(sep=' ') if event else '')
                if status != '准时发货':
                    late_keys.add(late_key(r))
            if late_keys:
                if progress:progress('正在核查异常订单SKU净实付金额')
                money_fields = ['采购渠道','渠道订单编号', lookup['mtsku']]
                money_columns = [h for h in headers if h in ('整单实付/元','实付金额','实付金额/元',
                                    '订单实付金额','订单实付金额/元','采购成本/元','订单商品实际补货数',
                                    '退款单号','退款状态','退款金额','退款金额/元')]
                amounts = calculate_late_paid((reader or iter_rows)(inputs['orders_path'],
                                              required=money_fields, optional=money_columns), late_keys)
                for r in winners.values():
                    item = amounts.get(late_key(r))
                    if item is not None:
                        r.update(SKU净实付金额=item.net_paid, 金额状态=item.status, 金额依据=item.reason)
        scope=defaultdict(lambda:[0,0]);suppliers=defaultdict(lambda:[0,0]);owners=defaultdict(lambda:[0,0])
        for r in winners.values():
            pay=parse_time(r['支付时间']);ship=parse_time(r['发货时间']);collect=parse_time(r.get('揽收时间'))
            if pickup_basis:
                event=valid_event(r)
                status='延迟未发' if event is None else '准时发货' if (event-pay).total_seconds()<=172800 else '超时发货'
                if category_day:
                    if r['时效依据']=='48H发货':counts['采用48H发货的考核行数']+=1
                    if not r['一级类目']:counts['未匹配一级类目的考核行数']+=1
            elif daily_shipping:
                status=r['备注状态']
            elif shipping_basis:
                # T+3观察门槛保证目标支付日全部订单已超过48小时。
                status=shipping_assessment_status(r['支付时间'],r['发货时间'])
                descriptions={k:str(v) for k,v in json.loads(r['原行JSON']).items() if '揽收失败' in str(v)}
                if descriptions:
                    assessment_notes.append(dict(blocking=False,采购渠道=r['采购渠道'],渠道订单编号=r['渠道订单编号'],mtSku=r['mtSku'],发货时间=r.get('发货时间',''),揽收时间=r.get('揽收时间',''),备注状态=status,物流描述='；'.join(f'{k}：{v}' for k,v in descriptions.items()),处理说明='按发货时间判定；揽收时间及失败描述仅辅助提示，不自动判红线或额外罚款',_source_row=r['_source_row']))
            else:
                overdue=(ship is not None and (ship-pay).total_seconds()>172800 and not (collect is not None and (collect-pay).total_seconds()<=172800)) or (ship is None and collect is not None and (collect-pay).total_seconds()>172800)
                delayed=ship is None and collect is None and parse_time(r.get('快递签收时间')) is None and parse_time(r.get('门店收货时间')) is None and not r.get('物流单号','').strip() and r['订单状态'].strip() in ALLOW and (reference-pay).total_seconds()>172800
                status='超时发货' if overdue else '延迟未发' if delayed else '准时发货'
            event_label='发货' if r.get('时效依据')=='48H发货' else '揽收'
            r.update(备注状态=status,过滤原因='',选行依据=f'仅排除整单取消或全额退款，保留部分退款SKU；采购渠道+渠道订单编号+mtSku；最早有效{event_label}；无效排后，同值按源行' if pickup_basis else '排除整单取消或全额退款，保留部分退款SKU；同订单SKU取最早有效发货副本' if daily_shipping else '状态联筛后，采购渠道+渠道订单编号+mtSku；最早可解析发货；空排后，同值按源行')
            counts[status]+=1;writers['timeliness_orders'].add(r);n=int(status=='准时发货')
            for flag in (False,True) if r['p0'] else (False,):
                for scope_key in ('timeliness',r['identity']):
                    a=scope[(scope_key,flag)];a[0]+=n;a[1]+=1
                a=suppliers[(r['supplier'],r['owner'],r['identity'],flag)];a[0]+=n;a[1]+=1
                a=owners[(r['owner'],r['identity'],flag)];a[0]+=n;a[1]+=1
    finally:
        if pending is not None:pending.close()
        for w in writers.values():w.close()
    metrics=[]
    for flag in (False,True):
        for name,label in [('timeliness','准时发货率'),('partner','集采商准时发货率'),('link','网采链接准时发货率'),('pending','待匹配准时发货率')]:
            n,d=scope[(name,flag)];missing=flag and p0_skus is None
            metrics.append(dict(key=name+('_p0' if flag else ''),label=(label.replace('准时发货','准时揽收') if pickup_basis else label)+('（P0）' if flag else ''),numerator=None if missing else n,denominator=None if missing else d,rate=None if missing or not d else n/d,p0=flag,parent=None if name=='timeliness' else 'timeliness'+('_p0' if flag else ''),level=1 if name=='timeliness' else 2,dimension={},unit='rate'))
    if p0_skus is not None:
        for groups in (suppliers,owners):
            for key in list(groups):groups.setdefault((*key[:-1],True),[0,0])
    rows=[dict(supplier=s,**supplier_identifiers(mapping,s),owner=o,identity=i,p0=f,numerator=n,denominator=d,rate=n/d if d else None) for (s,o,i,f),(n,d) in sorted(suppliers.items()) if i=='partner']
    owner_rows=[dict(owner=o,identity=i,p0=f,numerator=n,denominator=d,rate=n/d if d else None) for (o,i,f),(n,d) in sorted(owners.items()) if i=='partner']
    for item in files:
        stat=Path(item['path']).stat()
        if stat.st_size!=item['size'] or stat.st_mtime_ns!=item['mtime_ns']:raise ValueError('计算期间输入发生变化')
    result=dict(business_date=business.isoformat(),metrics=metrics,supplier_rows=rows,owner_rows=owner_rows,details=paths,mapping=mapping,provenance=dict(files=files,engine_sources=[fingerprint(Path(__file__).with_name(v),'engine_source') for v in ('timeliness.py','shortage.py','inputs.py','xlsx_reader.py')],engine_version='timeliness-20261028.1',business_date=business.isoformat(),observation_date=observation.isoformat(),reference_time=reference.isoformat(sep=' '),mapping_date=inputs['mapping_date'],p0_month=business.strftime('%Y-%m'),p0_version=inputs.get('p0_version'),p0_status='待清单' if p0_skus is None else '已提供',raw_p0_count=None if p0_skus is None else len(p0),filter_counts=dict(counts),valid_order_sku_count=len(winners),result_kind='新口径历史补算候选，非原日已发布结果',elapsed_seconds=round(time.monotonic()-started,3),computed_at=datetime.now(timezone.utc).isoformat()))

    if daily_shipping:
        result['provenance'].update(engine_version=SHIPPING_DAILY_ENGINE_VERSION,
            shipping_status='已核算', result_kind='48H准时发货新口径',
            timeliness_rule='订单SKU按48小时发货，缺发货时核验揽收及物流凭证；排除整单取消或全额退款，保留部分退款SKU')
        result['provenance']['engine_sources'].append(fingerprint(Path(__file__).with_name('shipping_payment.py'),'engine_source'))
    if shipping_basis:
        result['assessment_notes']=assessment_notes
        result['provenance'].update(engine_version='timeliness-assessment-20261112.1',assessment_rule='状态联筛及最早可解析发货选行后，发货时间减支付时间不超过48小时判为准时；成熟观察期无有效发货时间为延迟未发，揽收信息不替代发货时间',assessment_notes=assessment_notes)
    if pickup_basis:
        rule='支付时间≤揽收时间≤观察日日终，支付至最早有效揽收间隔≤172800秒准时；成熟观察期无有效揽收为延迟未发；发货、单号、签收不替代揽收'
        version=CATEGORY_PICKUP_RULE_VERSION if category_day else PICKUP_RULE_VERSION
        if category_day:
            rule='考核日商品主档一级类目为雪糕/冰淇淋/食用冰、速冻食品或乳品的SKU，使用最早有效发货时间；其余使用最早有效揽收时间。有效时间在支付时间与观察日日终之间，且支付后172800秒内为准时'
            result['provenance']['category_master_date']=category_day.isoformat()
        result['provenance'].update(engine_version='timeliness-'+version,timeliness_basis='pickup48h',pickup_rule_version=version,timeliness_rule=rule+'；仅整单取消或全额退款排除，部分退款SKU保留考核',pickup_status='已重算')
        if assessment:
            result['assessment_notes']=[]
            result['provenance'].update(assessment_rule=rule,assessment_notes=[])
    else:
        result['provenance']['timeliness_basis']=assessment_basis
    return result
