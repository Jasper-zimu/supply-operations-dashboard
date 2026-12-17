"""只读保存结果的新版展示及导出；不写库、不重跑原始工作簿。"""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
import xlsxwriter
from .dashboard_days import dashboard_days
from .export import query_matches

FIRST_DAY='2026-10-26'
SUPPLIER_ORDER=('shortage','timeliness','refund','procurement')
NAMES={'shortage':'缺品率','timeliness':'48H有效揽收率','procurement':'采购净金额','refund':'商责售后退款率'}


def metric_name(metric,data=None):
    if metric!='timeliness':return NAMES[metric]
    from .pickup_history import confirmed_pickup
    from .timeliness import SHIPPING_DAILY_PAYMENT_START, confirmed_daily_shipping
    if data and (confirmed_daily_shipping(data) or data.get('business_date','') >= SHIPPING_DAILY_PAYMENT_START):
        return '48H准时发货率'
    if data is not None and not confirmed_pickup(data):return '准时发货率（历史发货口径）'
    return NAMES[metric]


def bounds(start,end):
    a,b=date.fromisoformat(start),date.fromisoformat(end)
    if not 0 <= (b-a).days < 62:raise ValueError('查询范围须为正序且不超过62天')
    return a,b


def _empty(row):
    return row is None or row.get('denominator') in (0,'0',None) and row.get('numerator') in (0,'0',None)


def _shortage_sets(data,flag,kind='rate',category=None):
    import pyarrow.parquet as pq
    identities={'link','pending'}
    def collect(role,category=None):
        filename=data.get('details',{}).get(role)
        if not filename or not Path(filename).is_file():raise ValueError('保存的网采明细缺失，无法可靠合并SKU')
        file=pq.ParquetFile(filename)
        required=['identity','牵牛花sku']+(['p0'] if flag else [])+(['一级分类','二级分类'] if category else [])
        if not set(required)<=set(file.schema_arrow.names):raise ValueError('保存的网采明细字段不完整')
        values=set()
        for batch in file.iter_batches(columns=required,batch_size=50000):
            for r in batch.to_pylist():
                if r['identity'] not in identities or flag and not r.get('p0'):continue
                if category and (r['一级分类'],r['二级分类'])!=category:continue
                if r['牵牛花sku']:values.add(r['牵牛花sku'])
        return values
    base=collect('web_supply')
    numerator=collect('batch_shortage' if kind=='batch' else 'web_shortage',category)
    return len(numerator),len(base)


def normalized_metrics(result):
    data=result['data'];metric=result['metric'];original=data.get('metrics',[])
    output=[deepcopy(r) for r in original if not any(part in ('link','pending','batch_link','batch_pending') for part in r['key'].split(':')) and r['key'] not in ('link_p0','pending_p0','batch_link_p0','batch_pending_p0')]
    groups={}
    for r in original:
        key=r['key']
        if key.startswith('category:'):
            parts=key.split(':')
            if len(parts)<3 or parts[1] not in ('link','pending'):continue
            parts[1]='link';target=':'.join(parts)
        elif key in ('link','pending','link_p0','pending_p0','batch_link','batch_pending','batch_link_p0','batch_pending_p0'):
            target=key.replace('pending','link')
        else:continue
        groups.setdefault(target,[]).append(r)
    indexed={r['key']:r for r in original}
    for key,items in groups.items():
        merged=deepcopy(items[0]);merged['key']=key
        merged['label']=merged.get('label',key).replace('身份待匹配','网采链接').replace('待匹配','网采链接')
        merged['parent']=(merged.get('parent') or '').replace('pending','link') or None
        if isinstance(merged.get('dimension'),dict) and merged['dimension'].get('identity')=='pending':merged['dimension']['identity']='link'
        merged['source_keys']=[r['key'] for r in items]
        if metric=='procurement':
            merged['amount']=None if any(r.get('amount') is None for r in items) else str(sum((Decimal(str(r['amount'])) for r in items),Decimal(0)))
        elif metric=='shortage':
            flag=bool(merged.get('p0'));suffix='_p0' if flag else ''
            roots=[indexed.get('link'+suffix),indexed.get('pending'+suffix)]
            union_needed=all(not _empty(r) for r in roots) or sum(not _empty(r) for r in items)>1
            if union_needed:
                try:
                    category=(merged['dimension']['category1'],merged['dimension']['category2']) if key.startswith('category:') else None
                    kind='batch' if key.startswith('batch_') or category and category[0]=='起批异常' else 'rate'
                    n,d=_shortage_sets(data,flag,kind,category)
                    merged.update(numerator=n,denominator=d,rate=n/d if d else None)
                except ValueError as exc:merged.update(numerator=None,denominator=None,rate=None,presentation_status=str(exc))
            else:
                chosen=next((r for r in items if not _empty(r)),items[-1]);merged.update({k:chosen.get(k) for k in ('numerator','denominator','rate')})
        else:
            # 订单指标已按业务键去重后分配唯一身份，金额与记录数可相加。
            if any(r.get('denominator') is None for r in items):merged.update(numerator=None,denominator=None,rate=None)
            else:
                n=sum((Decimal(str(r.get('numerator') or 0)) for r in items),Decimal(0));d=sum((Decimal(str(r['denominator'])) for r in items),Decimal(0))
                merged.update(numerator=str(n),denominator=str(d),rate=float(n/d) if d else None)
        output.append(merged)
    return output


def presentation_days(store,start,end):
    from .supplier_directory import load_directory
    directory=load_directory(store.path.parent)
    a,b=bounds(start,end);raw=[]
    cursor=a
    while cursor<=b:
        last=min(b,cursor+timedelta(days=30))
        raw.extend(dashboard_days(store,last.isoformat(),(last-cursor).days+1));cursor=last+timedelta(days=1)
    for day in raw:
        for metric,result in day['results'].items():
            if result is None:continue
            if day['dashboard_date']<FIRST_DAY:
                day['results'][metric]=None;continue
            body=result['data'];pro=body.get('provenance',{})
            compact={k:result.get(k) for k in ('id','metric','business_date','revision','mapping_version','rule_version','p0_version')}
            compact['data']={'metrics':normalized_metrics(result),'supplier_rows':deepcopy(body.get('supplier_rows',[])),
                'owner_rows':deepcopy(body.get('owner_rows',[])),'provenance':{k:deepcopy(pro.get(k)) for k in ('observation_date','snapshot_date','supply_date','master_date','daily_source_policy','result_kind','mapping_notice','p0_status','p0_version','files','timeliness_basis','pickup_rule_version','pickup_status','pickup_candidate_id','pickup_notice')}}
            if directory is not None:
                compact['data']['supplier_rows']=directory.project(compact['data']['supplier_rows'],partner_only=True)
                compact['data']['supplier_directory']=directory.metadata()
            day['results'][metric]=compact
    return raw


def presentation_export(store,start,end,folder,view='daily',channel='all',p0='all',section='core',query='',owner='',visible_keys=None):
    if view not in ('daily','supplier') or channel not in ('all','partner','link','local') or p0 not in ('all','only','exclude') or section not in ('core','category','owner'):raise ValueError('导出筛选无效')
    if visible_keys is not None and (not isinstance(visible_keys,list) or len(visible_keys)>1000 or any(not isinstance(k,str) or len(k)>500 for k in visible_keys)):raise ValueError('导出可见指标参数无效')
    selected=set(visible_keys) if visible_keys is not None else None
    days=presentation_days(store,start,end);folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(suffix='.xlsx',dir=folder,delete=False) as f:path=Path(f.name)
    try:
        with xlsxwriter.Workbook(path,{'strings_to_formulas':False,'strings_to_urls':False}) as wb:
            ws=wb.add_worksheet('日数据趋势' if view=='daily' else '供应商分析');source=wb.add_worksheet('来源与版本')
            source.write_row(0,0,['看板日期','指标','业务日期','修订','结果编号','规则版本','来源说明','揽收补算版本','时效口径']);line=1
            collected={}
            for i,day in enumerate(days):
                for metric,result in day['results'].items():
                    if not result:continue
                    pro=result['data']['provenance']
                    source.write_row(line,0,[day['dashboard_date'],metric_name(metric,result['data']),result['business_date'],result['revision'],result['id'],pro.get('pickup_rule_version') if metric=='timeliness' else result['rule_version'],pro.get('result_kind'),pro.get('pickup_candidate_id'),pro.get('timeliness_basis')]);line+=1
                    if view=='supplier':
                        for r in result['data']['supplier_rows']:
                            if r.get('identity')!='partner' or r.get('p0'):continue
                            key=('id',str(r['supplier_id'])) if r.get('supplier_id') else ('no',r['supplier_no']) if r.get('supplier_no') else ('unmerged',metric,r.get('supplier'))
                            target=collected.setdefault(key,{'name':r.get('supplier'),'no':r.get('supplier_no') or r.get('supplier_code'),'owners':set(),'match':False,'cells':{}})
                            target['owners'].add(r.get('owner') or '未匹配')
                            target['cells'][3+i*4+SUPPLIER_ORDER.index(metric)]=float(r['amount']) if metric=='procurement' and r.get('amount') is not None else r.get('rate')
                    elif section=='owner':
                        for r in result['data']['owner_rows']:
                            if r.get('identity')!='partner' or r.get('owner') in (None,'','待匹配','未匹配','未知','待核查'):continue
                            if metric=='refund' and r.get('p0') or p0=='only' and not r.get('p0') or p0=='exclude' and r.get('p0'):continue
                            key=(r['owner'],metric,bool(r.get('p0')));target=collected.setdefault(key,{'name':r['owner'],'detail':NAMES[metric]+('（P0）' if r.get('p0') else ''),'cells':{}})
                            target['cells'][i+2]=float(r['amount']) if metric=='procurement' and r.get('amount') is not None else r.get('rate')
                    else:
                        for r in result['data']['metrics']:
                            key=r['key'];category=key.startswith('category:');identity=r.get('dimension',{}).get('identity') if isinstance(r.get('dimension'),dict) else None
                            if selected is not None and metric+'|'+key not in selected:continue
                            if selected is None and category and section!='category':continue
                            if not category:identity='partner' if key in ('partner','partner_p0','batch_partner','batch_partner_p0') else 'link' if key in ('link','link_p0','batch_link','batch_link_p0') else 'local' if metric=='procurement' and key in ('local','local_p0') else None
                            if identity not in (('partner','link','local') if metric=='procurement' else ('partner','link')) or channel!='all' and channel!=identity:continue
                            if metric=='refund' and r.get('p0') or p0=='only' and not r.get('p0') or p0=='exclude' and r.get('p0'):continue
                            title='起批异常' if key.startswith('batch_') or category and r.get('dimension',{}).get('category1')=='起批异常' else NAMES[metric]
                            detail=({'partner':'集采商','link':'网采链接','local':'地采'}[identity])+(' · P0' if r.get('p0') else ' · 整体')+(' / '+r.get('label','') if category else '')
                            target=collected.setdefault((metric,key),{'name':title,'detail':detail,'cells':{}})
                            target['cells'][i+2]=float(r['amount']) if metric=='procurement' and r.get('amount') is not None else r.get('rate')
            source_end=line
            current_directory=next((r['data'].get('supplier_directory') for d in days for r in d['results'].values() if r and r['data'].get('supplier_directory')),None)
            headers=['供应商','业务编号','商管负责人（SRM当前）' if current_directory else '负责人（保存归属）']+[d['dashboard_date']+' '+NAMES[m] for d in days for m in SUPPLIER_ORDER] if view=='supplier' else ['负责人' if section=='owner' else '指标名称','指标明细']+[d['dashboard_date'] for d in days]
            ws.write_row(0,0,headers)
            line=1
            for target in collected.values():
                if view=='supplier' and (not query_matches({'supplier':target['name'],'supplier_no':target['no']},query) or owner and owner not in target['owners']):continue
                ws.write_row(line,0,[target['name'],target['no'],' / '.join(sorted(target['owners']))] if view=='supplier' else [target['name'],target['detail']])
                for col,val in target['cells'].items():
                    if val is not None:ws.write(line,col,val)
                line+=1
            ws.freeze_panes(1,2);ws.set_column(0,1,28);ws.set_column(2,len(headers),20);source.set_column(0,6,24)
            source.write_row(source_end+2,0,['展示筛选',view,channel,p0,section,query,owner])
            if view=='supplier' and current_directory:source.write_row(source_end+3,0,['SRM当前主体与商管同步',current_directory['queried_at'],current_directory['policy'],current_directory['notice']])
    except Exception:path.unlink(missing_ok=True);raise
    return path
