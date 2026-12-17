"""只读保存Parquet的异步明细导出，串行流式写入，结果库不产生新版本。"""
from datetime import date,timedelta,datetime,timezone
from pathlib import Path
from queue import Queue,Empty
from threading import Thread,Event,RLock
from uuid import uuid4
from copy import deepcopy
import json
import traceback
import xlsxwriter
import pyarrow.parquet as pq
from .dashboard_days import dashboard_days,OFFSETS
from .presentation import bounds,NAMES,FIRST_DAY,metric_name
from .export import query_matches,display_detail_value
from .inputs import fingerprint
from .storage import encode
from hashlib import sha256

MAX_DATA_ROWS=1048575
SHEETS={'web_shortage':'网采缺品明细','batch_shortage':'起批异常明细','web_supply':'网采供给明细','local_shortage':'地采缺品明细','local_supply':'地采供给明细','timeliness_orders':'准时订单明细','timeliness_excluded':'准时排除明细','procurement':'采购明细','procurement_exceptions':'采购异常明细','refund_orders':'商责退款明细'}
COMMON={'shortage':['supplier','supplier_no','supplier_id','owner','identity','p0','牵牛花sku','供应商名称','采购spu','采购sku','供应来源','门店名称','门店编码','一级分类','二级分类','命中关键词','计划状态说明','_source_sheet','_source_row'],
 'timeliness':['supplier','supplier_no','supplier_id','owner','identity','p0','mtSku','采购渠道','渠道订单编号','支付时间','发货时间','揽收时间','订单状态','备注状态','过滤原因','选行依据','_source_sheet','_source_row'],
 'procurement':['supplier','supplier_no','owner','identity','p0','channel','sku','order_no','original_amount','successful_refund','amount','included','selection_basis','issues','date_basis','source_rows','selected_source_row'],
 'refund':['supplier','supplier_no','supplier_id','owner','identity','p0','mtSku','采购渠道','渠道订单编号','支付时间','快递签收时间','订单商品实际补货数','采购成本/元','支付状态','订单状态','responsibility','merchant','non_merchant','successful_refund','valid_denominator','denominator','keyword','exclusion','selected','selection_reason','退款状态','退款时间','退款金额/元','source_sheet','source_row']}
LABELS={'supplier':'供应商','supplier_no':'供应商业务编号','supplier_id':'SRM主体编号','owner':'保存负责人','identity':'原保存身份','p0':'P0','sku':'SKU','牵牛花sku':'SKU','mtSku':'SKU','channel':'采购渠道','order_no':'渠道订单编号','original_amount':'原金额','successful_refund':'成功退款金额','amount':'净金额','included':'纳入采购','selection_basis':'选行依据','issues':'异常说明','date_basis':'日期依据','source_rows':'来源行索引','selected_source_row':'选中原行','responsibility':'责任判定','merchant':'商责退款金额','non_merchant':'非商责退款金额','valid_denominator':'纳入退款分母','denominator':'退款专用分母金额','keyword':'责任关键词','exclusion':'排除原因','selected':'原行被选中','selection_reason':'原行选取依据','source_sheet':'来源工作表','source_row':'来源原行','_source_sheet':'来源工作表','_source_row':'来源原行'}
PREFIX=['看板日期','业务日期','指标','结果编号','结果修订','展示分类']


class Sheets:
    def __init__(self,wb):self.wb=wb;self.state={};self.counts={}
    def ensure(self,name,headers):
        current=self.state.get(name)
        if current is None or current[1]>MAX_DATA_ROWS or current[2]!=headers:
            number=self.counts.get(name,0)+1;self.counts[name]=number
            sheet=self.wb.add_worksheet(name if number==1 else f'{name}_{number}')
            sheet.write_row(0,0,headers);sheet.freeze_panes(1,0);sheet.set_column(0,len(headers)-1,23)
            current=[sheet,1,list(headers)];self.state[name]=current
        return current
    def write(self,name,headers,values):
        current=self.ensure(name,headers)
        sheet,line=current[:2]
        cooked=[]
        for label,value in zip(headers,values):
            if isinstance(value,(dict,list)):value=json.dumps(value,ensure_ascii=False)
            if isinstance(value,str) and len(value)>15000:
                for i in range(0,len(value),15000):self.write('长文本',['明细工作表','Excel行号','字段','分段','内容'],[sheet.name,line+1,label,i//15000+1,value[i:i+15000]])
                value=f'长文本已分段保留，见长文本表：{sheet.name}第{line+1}行 / {label}'
            cooked.append(value)
        sheet.write_row(line,0,cooked);current[1]+=1


def validate(options):
    if not isinstance(options,dict):raise ValueError('导出请求须为对象')
    allowed={'mode','metric','start','end','view','channel','p0','query','owner','fields','section','versions','timeliness_basis'}
    if set(options)-allowed:raise ValueError('明细导出参数无效')
    opts={'mode':'single','metric':'shortage','view':'daily','channel':'all','p0':'all','fields':'common','query':'','owner':'','section':'core','timeliness_basis':'pickup48h',**options}
    for k,v in opts.items():
        if k!='versions' and (not isinstance(v,str) or len(v)>1000):raise ValueError('明细筛选须为有效文本')
    bounds(opts.get('start',''),opts.get('end',''))
    if opts['mode'] not in ('single','all') or opts['metric'] not in NAMES or opts['view'] not in ('daily','supplier','overview') or opts['channel'] not in ('all','partner','link','local') or opts['p0'] not in ('all','only','exclude') or opts['fields'] not in ('common','full') or opts['section'] not in ('core','category','owner'):raise ValueError('明细筛选无效')
    if opts['view']=='supplier':opts.update(channel='partner',p0='all')
    if opts['section']=='owner' and opts['view']=='daily':opts['channel']='partner'
    versions=opts.get('versions',{})
    if opts['timeliness_basis'] not in ('pickup48h','historical'):raise ValueError('时效导出口径无效')
    if not isinstance(versions,dict) or len(versions)>248 or any(not isinstance(k,str) or v is not None and not isinstance(v,str) for k,v in versions.items()):raise ValueError('保存版本参数无效')
    return opts


def frozen_results(store,opts):
    out=[];a,b=bounds(opts['start'],opts['end']);cursor=a
    while cursor<=b:
        end=min(cursor+timedelta(days=30),b)
        for d in dashboard_days(store,end.isoformat(),(end-cursor).days+1):
            for metric,result in d['results'].items():
                if opts['mode']=='single' and metric!=opts['metric']:continue
                day=d['dashboard_date'];key=day+'|'+metric
                if key in opts.get('versions',{}):
                    version=opts['versions'][key]
                    # 页面只传原结果id；同id仍须保留页面实际选择的独立揽收版。
                    if not (metric=='timeliness' and opts.get('timeliness_basis','pickup48h')=='pickup48h' and result and result['id']==version):
                        result=store.get_result(metric,(date.fromisoformat(day)-timedelta(days=OFFSETS[metric])).isoformat(),version) if version else None
                    if version and result is None:raise ValueError('所选页面版本已不可读取')
                    if result:
                        pro=result['data'].get('provenance',{})
                        observation=pro.get('observation_date') or result['data'].get('observation_date') or pro.get('snapshot_date')
                        if observation and observation!=day:raise ValueError('所选保存版本不属于该看板观察日')
                if metric=='timeliness' and result and opts.get('timeliness_basis')=='historical':
                    result=store.get_result(metric,result['business_date'],result['id'])
                if day<FIRST_DAY:result=None
                ref={'dashboard_date':day,'metric':metric,'result_id':result['id'] if result else None,'business_date':result['business_date'] if result else None}
                if metric=='timeliness' and result:
                    from .pickup_history import confirmed_pickup
                    from .timeliness import confirmed_daily_shipping
                    if confirmed_pickup(result['data']):
                        data=deepcopy(result['data']);pro=data['provenance']
                        ref['pickup_snapshot']=dict(data=data,data_hash=sha256(encode(data).encode()).hexdigest(),
                            candidate_id=pro.get('pickup_candidate_id'),p0_version=result.get('p0_version'),
                            detail_proofs=[fingerprint(p,'frozen_pickup_detail') for p in data.get('details',{}).values()])
                    elif not confirmed_daily_shipping(result['data']) and opts.get('timeliness_basis','pickup48h')!='historical':
                        ref.update(result_id=None,business_date=None,pickup_status='待重算')
                out.append(ref)
        cursor=end+timedelta(days=1)
    return out


def resolved_result(store,ref):
    """从提交时的数据摘要及明细指纹恢复揽收版，不跟随之后的补算选择。"""
    result=store.get_result(ref['metric'],ref['business_date'],ref['result_id'])
    snapshot=ref.get('pickup_snapshot')
    if snapshot:
        from .pickup_history import confirmed_pickup,_verify
        data=snapshot['data']
        if not confirmed_pickup(data) or sha256(encode(data).encode()).hexdigest()!=snapshot['data_hash']:
            raise ValueError('冻结揽收版本校验失败，请重新提交导出')
        if {p['path'] for p in snapshot['detail_proofs']}!=set(data.get('details',{}).values()):
            raise ValueError('冻结揽收明细留证不完整')
        for proof in snapshot['detail_proofs']:_verify(proof)
        result['data']=deepcopy(data);result['p0_version']=snapshot.get('p0_version')
    return result


def channel_kind(row,role):
    if role.startswith('local_'):return 'local'
    value=str(row.get('channel') or row.get('采购渠道') or row.get('供应来源') or '').strip().lower()
    if value in ('1688','pdd','web'):return 'web'
    if value in ('local','xianxia','本地线下','产地直发','其他线上'):return 'local'
    if not value and (role.startswith('web_') or role=='batch_shortage'):return 'web'
    return 'other'


def matched(row,role,opts):
    identity=row.get('identity');kind=channel_kind(row,role);local=kind=='local'
    local_procurement=local and role in ('procurement','procurement_exceptions')
    if opts['view']!='overview' and kind!='web' and not (local_procurement and opts['view']=='daily' and opts['section']!='owner'):return False
    if opts['channel']=='local' and not local_procurement:return False
    if opts['channel']=='partner' and (identity!='partner' or local):return False
    if opts['channel']=='link' and (identity not in ('link','pending') or local):return False
    if opts['view']=='supplier' and identity!='partner':return False
    if opts['p0']=='only' and not row.get('p0'):return False
    selection=opts.get('_supplier_selection')
    if opts['view']=='supplier' and selection is not None:
        if row.get('supplier_id'):
            if str(row['supplier_id']) not in selection['ids']:return False
        elif row.get('supplier_no'):
            if row['supplier_no'] not in selection['numbers']:return False
        elif row.get('supplier') not in selection['names']:return False
        return True
    if opts['owner'] and row.get('owner')!=opts['owner']:return False
    if opts['section']=='owner' and opts['view']=='daily' and row.get('owner') in ('待匹配','未匹配','未知','待核查','',None):return False
    return query_matches(row,opts['query'])


def selected_suppliers(store,refs,opts):
    # 与供应商页面一致：先按展示名称/编号及任一保存负责人选主体，
    # 再保留这些主体在其余日期和指标中的历史数据，不能再按逐行负责人截断。
    from .supplier_directory import load_directory
    directory=load_directory(store.path.parent)
    grouped={}
    for ref in refs:
        if not ref['result_id']:continue
        result=resolved_result(store,ref)
        rows=result['data'].get('supplier_rows',[])
        if directory is not None:rows=directory.project(rows,partner_only=True)
        for row in rows:
            if row.get('identity')!='partner' or row.get('p0'):continue
            key=('id',str(row['supplier_id'])) if row.get('supplier_id') else ('no',row['supplier_no']) if row.get('supplier_no') else ('unmerged',ref['metric'],row.get('supplier'))
            item=grouped.setdefault(key,{'name':row.get('supplier'),'number':row.get('supplier_no') or row.get('supplier_code'),'ids':set(),'numbers':set(),'owners':set()})
            if row.get('supplier_id'):item['ids'].add(str(row['supplier_id']))
            if row.get('supplier_no'):item['numbers'].add(row['supplier_no'])
            item['owners'].add(row.get('owner'))
    out={'ids':set(),'numbers':set(),'names':set(),'owners_by_no':{},'owners_by_id':{}}
    for item in grouped.values():
        if not query_matches({'supplier':item['name'],'supplier_no':item['number']},opts['query']) or opts['owner'] and opts['owner'] not in item['owners']:continue
        out['ids'].update(item['ids']);out['numbers'].update(item['numbers']);out['names'].add(item['name'])
        if directory is not None:
            for no in item['numbers']:
                out['owners_by_no'][no]=directory.project([{'supplier_no':no}])[0]['owner']
            for identity in item['ids']:
                projected=directory.project([{'supplier_id':identity}])
                if projected:out['owners_by_id'][identity]=projected[0]['owner']
    return out


def build_detail(store,job,folder,progress):
    opts=dict(job['options']);target=folder/(job['id']+'.xlsx');partial=folder/(job['id']+'.partial.xlsx')
    if opts['view']=='supplier':opts['_supplier_selection']=job.get('supplier_selection') or selected_suppliers(store,job.get('selection_results',job['results']),opts)
    rows_written=0;warnings=[];sources=0
    try:
        with xlsxwriter.Workbook(partial,{'constant_memory':True,'strings_to_formulas':False,'strings_to_urls':False}) as wb:
            sheets=Sheets(wb)
            for ref in job['results']:
                day,metric=ref['dashboard_date'],ref['metric']
                if not ref['result_id']:
                    warnings.append(day+' '+NAMES[metric]+'无保存结果')
                    sheets.write('导出清单',['看板日期','指标','业务日','明细表','导出行数','状态'],[day,NAMES[metric],None,None,0,'待计算，未借用其他日期'])
                    continue
                result=resolved_result(store,ref);body=result['data'];details=body.get('details',{})
                metric_label=metric_name(metric,body)
                from .pickup_history import confirmed_pickup
                pickup=metric=='timeliness' and confirmed_pickup(body)
                if not details:raise ValueError(f'{day} {metric_label}缺少保存明细')
                sources+=1
                for role,filename in details.items():
                    if opts['view']!='overview' and role.startswith('local_'):continue
                    path=Path(filename)
                    if not path.is_file():raise ValueError(f'保存明细不存在：{path}')
                    file=pq.ParquetFile(path);schema=file.schema_arrow.names
                    if file.metadata.num_rows==0:
                        name=SHEETS.get(role,role[:20])
                        columns=schema if opts['fields']=='full' else [k for k in COMMON[metric] if k in schema]
                        sheets.ensure(name,PREFIX+['48H揽收判定' if pickup and k=='备注状态' else LABELS.get(k,k) if opts['fields']=='common' else k for k in columns])
                        sheets.write('导出清单',['看板日期','指标','业务日','明细表','导出行数','状态'],[day,metric_label,ref['business_date'],name,0,'保存的合法空明细，0行'])
                        continue
                    if 'identity' not in schema and opts['view']!='overview':raise ValueError('保存明细缺少身份字段，不能可靠筛选')
                    if opts['p0']=='only' and 'p0' not in schema:raise ValueError('保存明细缺少P0字段')
                    if opts['owner'] and 'owner' not in schema:raise ValueError('保存明细缺少负责人字段')
                    columns=schema if opts['fields']=='full' else [k for k in COMMON[metric] if k in schema]
                    current_owners=opts.get('_supplier_selection',{}).get('owners_by_no',{})
                    current_ids=opts.get('_supplier_selection',{}).get('owners_by_id',{})
                    use_current=bool(current_owners or current_ids)
                    if use_current:columns=list(dict.fromkeys(columns+['owner','saved_owner']))
                    filter_keys=[k for k in ('identity','channel','采购渠道','供应来源','p0','owner','supplier','supplier_no','supplier_id','supplier_code') if k in schema]
                    read_columns=[k for k in dict.fromkeys(columns+filter_keys) if k in schema]
                    name=SHEETS.get(role,role[:20]);headers=PREFIX+['商管负责人（SRM当前）' if use_current and k=='owner' else '原保存负责人' if use_current and k=='saved_owner' else '48H揽收判定' if pickup and k=='备注状态' else LABELS.get(k,k) if opts['fields']=='common' else k for k in columns]
                    count=0
                    for batch in file.iter_batches(columns=read_columns,batch_size=2000):
                        progress(f'正在生成 {day} {metric_label} / {name}，已导出 {rows_written:,} 行',rows_written)
                        for r in batch.to_pylist():
                            if use_current:
                                owner=current_owners.get(r.get('supplier_no')) or current_ids.get(str(r.get('supplier_id') or ''))
                                if owner is not None:r={**r,'saved_owner':r.get('owner'),'owner':owner}
                            if not matched(r,role,opts):continue
                            kind=channel_kind(r,role)
                            label='地采' if kind=='local' else '其他来源 / 排除记录' if kind=='other' else '集采商' if r.get('identity')=='partner' else '网采链接'
                            values=[day,ref['business_date'],metric_label,result['id'],result['revision'],label]+[display_detail_value(k,r.get(k),pickup) for k in columns]
                            sheets.write(name,headers,values);count+=1;rows_written+=1
                    sheets.write('导出清单',['看板日期','指标','业务日','明细表','导出行数','状态'],[day,metric_label,ref['business_date'],name,count,'完整导出；异常/排除表不可与主表直接相加' if 'exception' in role or 'excluded' in role else '完整导出'])
                metadata={'看板日期':day,'指标':metric_label,'业务日期':ref['business_date'],'结果编号':result['id'],'修订':result['revision'],'规则版本':result['rule_version'],'映射版本':result['mapping_version'],'P0版本':result.get('p0_version'),'输入与来源':result.get('inputs'),'保存来源':body.get('provenance',{}),'原保存归属':result.get('mapping',{})}
                if pickup:
                    metadata.update(规则版本=body['provenance']['pickup_rule_version'],
                        揽收补算版本=ref.get('pickup_snapshot',{}).get('candidate_id'),
                        冻结揽收数据摘要=ref.get('pickup_snapshot',{}).get('data_hash'))
                    for proof in ref.get('pickup_snapshot',{}).get('detail_proofs',[]):
                        from .pickup_history import _verify
                        _verify(proof)
                for key,val in metadata.items():sheets.write('来源与版本',['看板日期','指标','项目','内容'],[day,metric_label,key,val])
            if not sources:raise ValueError('所选范围没有可导出的保存结果')
            sheets.write('来源与版本',['看板日期','指标','项目','内容'],['筛选',None,'导出参数',job['options']])
            if job.get('supplier_directory'):sheets.write('来源与版本',['看板日期','指标','项目','内容'],['口径',None,'SRM当前主体与商管同步',job['supplier_directory']])
            sheets.write('来源与版本',['看板日期','指标','项目','内容'],['口径',None,'P0与身份','去除P0仅隐藏汇总子行，整体明细仍含P0；网采链接包含原link和pending，原保存身份另列；不重算原始工作簿。'])
        partial.replace(target)
        return {'file':str(target),'row_count':rows_written,'warnings':warnings}
    except Exception:
        partial.unlink(missing_ok=True);raise


class DetailExportManager:
    def __init__(self,store,folder):
        self.store=store;self.folder=Path(folder);self.folder.mkdir(parents=True,exist_ok=True)
        self.lock=RLock();self.stop=Event();self.queue=Queue();self.jobs={};self.thread=None
        for path in self.folder.glob('*.json'):
            try:
                job=json.loads(path.read_text(encoding='utf-8'))
                job.setdefault('created_at',datetime.fromtimestamp(path.stat().st_mtime,timezone.utc).isoformat())
                if job['status'] in ('queued','running'):job.update(status='interrupted',error='上次服务中断，请重新导出')
                self.jobs[job['id']]=job
            except (ValueError,KeyError):continue
    def start(self):
        self.thread=Thread(target=self._loop,name='只读明细导出队列',daemon=True);self.thread.start()
    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(10)
    def _save(self,job):
        tmp=self.folder/(job['id']+'.tmp');tmp.write_text(json.dumps(job,ensure_ascii=False),encoding='utf-8');tmp.replace(self.folder/(job['id']+'.json'))
    def submit(self,options):
        opts=validate(options)
        with self.lock:
            if sum(j['status'] in ('queued','running') for j in self.jobs.values())>=10:raise ValueError('导出队列已满，请等待已有任务完成')
            job={'id':uuid4().hex,'created_at':datetime.now(timezone.utc).isoformat(),'status':'queued','progress':'等待生成明细','row_count':0,'options':opts,'results':frozen_results(self.store,opts),'warnings':[]}
            if opts['view']=='supplier':
                job['selection_results']=frozen_results(self.store,{**opts,'mode':'all'})
                selected=selected_suppliers(self.store,job['selection_results'],opts)
                job['supplier_selection']={k:sorted(v) if isinstance(v,set) else v for k,v in selected.items()}
                from .supplier_directory import load_directory
                directory=load_directory(self.store.path.parent)
                if directory is not None:job['supplier_directory']=directory.metadata()
            self.jobs[job['id']]=job;self._save(job);self.queue.put(job['id'])
        return self.get(job['id'])
    def get(self,identity):
        with self.lock:
            value=self.jobs.get(identity)
            return deepcopy(value) if value else None
    def list(self):
        with self.lock:return [deepcopy(j) for j in sorted(self.jobs.values(),key=lambda j:j.get('created_at',''),reverse=True)[:50]]
    def _loop(self):
        while not self.stop.is_set():
            try:identity=self.queue.get(timeout=.1)
            except Empty:continue
            with self.lock:job=self.jobs[identity];job['status']='running';self._save(job)
            def progress(message,count):
                if self.stop.is_set():raise InterruptedError('服务关闭，明细未发布')
                with self.lock:job.update(progress=message,row_count=count)
            try:
                result=build_detail(self.store,job,self.folder,progress)
                with self.lock:job.update(result,status='succeeded',progress='明细生成完成')
            except Exception as exc:
                with self.lock:job.update(status='interrupted' if isinstance(exc,InterruptedError) else 'failed',error=str(exc),progress='未发布下载文件')
                (self.folder/(identity+'.log')).write_text(traceback.format_exc(),encoding='utf-8')
            finally:
                with self.lock:self._save(job)
                self.queue.task_done()
