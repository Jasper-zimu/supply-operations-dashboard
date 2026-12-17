"""缺品正式计算：来源可追溯，整体与分组独立集合去重。"""
from collections import defaultdict
from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
import re
import time
import pyarrow as pa
import pyarrow.parquet as pq
from .inputs import validate_inputs,fingerprint
from .xlsx_reader import iter_rows

WEB={'1688','pdd'}
OK={'本地线下','产地直发','其他线上'}
BASE=['牵牛花sku','供应商名称','采购spu','采购sku','供应来源','门店名称','_source_sheet','_source_row','supplier','supplier_code','supplier_no','supplier_id','owner','identity','p0','一级分类','二级分类','命中关键词','_priority','_store','计划状态说明','门店编码','牵牛花门店编码']

def match_key(value): return str(value or '').strip().replace('　','').replace(' ','').replace('（','(').replace('）',')')

class DetailWriter:
    def __init__(self,path):
        self.path=path; self.buffer=[]
        self.schema=pa.schema([(c,pa.int64() if c in ('_source_row','_priority') else pa.bool_() if c=='p0' else pa.string()) for c in BASE])
        self.writer=pq.ParquetWriter(path,self.schema,compression='zstd')
    def add(self,row):
        self.buffer.append({c:row.get(c,False if c=='p0' else 0 if c in ('_source_row','_priority') else '') for c in BASE})
        if len(self.buffer)>=50000:self.flush()
    def flush(self):
        if self.buffer:self.writer.write_table(pa.Table.from_pylist(self.buffer,schema=self.schema));self.buffer=[]
    def close(self):self.flush();self.writer.close()


def load_rules(path):
    rules=[]; seen=set()
    for r in iter_rows(path,required=['关键词','一级分类','二级分类'],sheets=['关键词','货源异常分类关键词对应表（新）'],first=True):
        if all(r[c] for c in ('关键词','一级分类','二级分类')) and r['关键词'] not in seen:
            rules.append(r);seen.add(r['关键词'])
    if not rules:raise ValueError('关键词没有有效规则')
    return rules


def load_mapping(path,source_date):
    suppliers={}; candidates=defaultdict(list)
    for r in iter_rows(path,required=['供应商名称'],optional=['负责人','商管负责人','代号','供应商代号','合作状态','是否合作商','所属供应商编码'],sheets=['合作商清单','供应商','供应商映射','SRM供应商','头部商清单']):
        name=r['供应商名称']
        if not name:continue
        state=r.get('合作状态') or r.get('是否合作商')
        identity='pending' if not state and r['_source_sheet']=='头部商清单' else 'partner' if not state or state in ('合作中','合作商','2','是') else 'link' if state in ('非合作商','网采链接') else 'pending'
        candidates[match_key(name)].append(dict(supplier=name,owner=r.get('商管负责人') or r.get('负责人') or '待匹配',code=r.get('供应商代号') or r.get('代号',''),identity=identity,source_sheet=r['_source_sheet'],source_row=r['_source_row'],supplier_no=r.get('所属供应商编码',''),cooperation_status=state or '清单成员'))
    for key,items in candidates.items():
        item=dict(items[0]); codes={x['code'] for x in items}; owners={x['owner'] for x in items}; identities={x['identity'] for x in items}; numbers={x['supplier_no'] for x in items}
        item['candidates']=items
        if len(codes)>1 or len(identities)>1 or len(numbers)>1:
            item.update(identity='pending',owner='待匹配',code='',supplier_no='',ambiguous=True)
        elif len(owners)>1:item['owner']='待匹配'
        suppliers[key]=item
    # 同一代号的门店必须归于同一个负责人；冲突保留待匹配，不能拆成多个供应商。
    code_owners=defaultdict(set)
    for item in suppliers.values():
        if item['code']:code_owners[item['code']].add(item['owner'])
    for item in suppliers.values():
        if item['code'] and len(code_owners[item['code']])>1:item['owner']='待匹配'
    normalize_code_groups(suppliers)
    return dict(status='恢复候选，待核查',source_date=source_date,source_path=str(path),suppliers=suppliers,note='按明确选择的映射清单恢复；未认定为原日计算身份，未使用日终推定。')


def calculate_shortage(inputs:dict,output_dir:Path,p0_skus:list[str]|None=None,progress=None)->dict:
    started=time.monotonic(); inputs=validate_inputs(inputs)
    output_dir=Path(output_dir).resolve();output_dir.mkdir(parents=True,exist_ok=True)
    def report(message):
        if progress:progress(message)
    files=[]
    for role in ('plan','master','supply','rules','mapping'):
        report('核验输入指纹：'+role);files.append(fingerprint(inputs[role+'_path'],role))
    rules=load_rules(inputs['rules_path']);mapping=load_mapping(inputs['mapping_path'],inputs['mapping_date'])
    if inputs.get('srm_history_path'):
        files.append(fingerprint(inputs['srm_history_path'],'srm_history'))
        apply_srm(mapping,inputs['srm_history_path'],inputs['business_date'])
    effective=set()
    for r in iter_rows(inputs['master_path'],required=['SKU编码','SKU商品标签']):
        if r['SKU编码'] and not any(t in r['SKU商品标签'] for t in ('组合','淘汰','时令')):effective.add(r['SKU编码'])
    if not effective:raise ValueError('有效主档SKU为空')
    p0=set(p0_skus or ())&effective
    def enrich(r):
        m=mapping['suppliers'].get(match_key(r['供应商名称']))
        r.update(supplier_code=m.get('supplier_no','') if m else '',supplier_no=m.get('supplier_no','') if m else '',supplier_id=str(m.get('supplier_id') or '') if m else '',supplier=(m.get('code') or m['supplier']) if m else r['供应商名称'],owner=m['owner'] if m else '待匹配',identity=m['identity'] if m else 'pending',p0=r['牵牛花sku'] in p0)
        return r
    winners={};batch_winners={}
    for r in iter_rows(inputs['plan_path'],required=['计划状态说明','供应商名称','供应来源','牵牛花sku'],optional=['门店编码','牵牛花门店编码','门店名称'],first=True):
        sku=r['牵牛花sku']; desc=r['计划状态说明']
        if sku not in effective or r['供应来源'].lower() not in WEB:continue
        if not any(c in r for c in ('门店编码','牵牛花门店编码','门店名称')):raise ValueError('计划缺少门店标识字段')
        extracted=re.search(r'sku【([^】]+)】',desc,re.I)
        if '大于单品SKU阈值' in desc and (not extracted or extracted[1].strip()!=sku):continue
        hit=next(((i,rule) for i,rule in enumerate(rules) if rule['关键词'] in desc),None)
        if hit is None:continue
        i,rule=hit;r.update({'一级分类':rule['一级分类'],'二级分类':rule['二级分类'],'命中关键词':rule['关键词'],'_priority':i})
        store=r.get('门店编码') or r.get('牵牛花门店编码') or r.get('门店名称','');r['_store']=store
        key=(store,sku)
        # 先分流再按计划优先级去重，避免起批winner压掉同店SKU的有效缺品。
        # 起批二级分类各保留一条，汇总再unique SKU；总起批不能相加两类分子。
        target=batch_winners if rule['一级分类']=='起批异常' else winners
        if target is batch_winners:key=(*key,rule['二级分类'])
        if key not in target or i<target[key]['_priority']:target[key]=enrich(r)
    # 每个范围、负责人及供应商分别去重SKU，绝不平均率。
    batch_scope=defaultdict(set)
    scope=defaultdict(lambda:[set(),set()]);supplier=defaultdict(lambda:[set(),set()]);owner=defaultdict(lambda:[set(),set()]);category=defaultdict(set)
    def aggregate(r,which,channel):
        sku=r['牵牛花sku']; scopes=['total',channel]
        if channel=='web':scopes.append(r['identity'])
        for flag in [False,True] if r['p0'] else [False]:
            for name in scopes:scope[(name,flag)][which].add(sku)
            if channel=='web':
                supplier[(r['supplier'],r['owner'],r['identity'],flag)][which].add(sku)
                owner[(r['owner'],r['identity'],flag)][which].add(sku)
            if channel=='web' and which==0:category[(r['identity'],r['一级分类'],r['二级分类'],flag)].add(sku)
    paths={key:str(output_dir/(key+'.parquet')) for key in ('web_shortage','batch_shortage','local_shortage','web_supply','local_supply')}
    writers={key:DetailWriter(path) for key,path in paths.items()}
    local_pairs=set();shortage_pairs=set();seen=set();scanned=0;valid=0;empty_store=0
    try:
        for r in winners.values():writers['web_shortage'].add(r);aggregate(r,0,'web')
        for r in batch_winners.values():
            writers['batch_shortage'].add(r)
            for flag in (False,True) if r['p0'] else (False,):
                batch_scope[('batch',flag)].add(r['牵牛花sku'])
                batch_scope[('batch_'+r['identity'],flag)].add(r['牵牛花sku'])
                category[(r['identity'],r['一级分类'],r['二级分类'],flag)].add(r['牵牛花sku'])
        for r in iter_rows(inputs['supply_path'],required=['牵牛花sku','供应商名称','采购spu','采购sku','供应来源'],optional=['门店名称','门店编码','牵牛花门店编码'],skip=('未上线门店货源','无需处理','无需采购')):
            scanned+=1
            if scanned%100000==0:report(f'货源已扫描{scanned:,}行，有效{valid:,}行，供给四字段去重{len(seen):,}行')
            sku=r['牵牛花sku']
            if sku not in effective:continue
            valid+=1;source=r['供应来源'].lower();r=enrich(r)
            if source not in WEB:
                store=match_key(r.get('门店名称',''))
                if store:local_pairs.add((store,sku))
                else:empty_store+=1
                if source not in OK:
                    writers['local_shortage'].add(r);aggregate(r,0,'local')
                    if store:shortage_pairs.add((store,sku))
            key=tuple(r[c] for c in ('牵牛花sku','供应商名称','采购spu','采购sku'))
            if key in seen:continue
            seen.add(key);channel='web' if source in WEB else 'local'
            writers[channel+'_supply'].add(r);aggregate(r,1,channel)
    finally:
        for writer in writers.values():writer.close()
    metrics=[]
    labels={'total':'总缺品率','web':'网采缺品率','partner':'集采商缺品率','link':'网采链接缺品率','pending':'身份待匹配缺品率','local':'地采缺品率','local_store':'店均地采缺品率'}
    parents={'total':None,'web':'total','partner':'web','link':'web','pending':'web','local':'total','local_store':'local'}
    def add_metric(name,label,n,d,flag=False,parent=None,dimension=None,level=1):
        unavailable=flag and p0_skus is None
        metrics.append(dict(key=name+('_p0' if flag else ''),label=label+('（P0）' if flag else ''),numerator=None if unavailable else n,denominator=None if unavailable else d,rate=None if unavailable or not d else n/d,p0=flag,level=level,parent=(parent+'_p0' if flag and parent else parent),dimension=dimension or {},unit='count' if name in ('local_store_shortage_count','local_store_supply_count') else 'rate'))
    store_count=len({x[0] for x in local_pairs})
    for flag in (False,True):
        for name,label in labels.items():
            if name=='local_store':
                n=sum(not flag or sku in p0 for _,sku in shortage_pairs);d=sum(not flag or sku in p0 for _,sku in local_pairs)
            else:n,d=map(len,scope[(name,flag)])
            add_metric(name,label,n,d,flag,parents[name],level=1 if name=='total' else 3 if name in ('partner','link','pending','local_store') else 2)
        for name,label in {'batch':'起批异常','batch_partner':'集采商起批异常','batch_link':'网采链接起批异常','batch_pending':'身份待匹配起批异常'}.items():
            denominator_scope='web' if name=='batch' else name.removeprefix('batch_')
            add_metric(name,label,len(batch_scope[(name,flag)]),len(scope[(denominator_scope,flag)][1]),flag,None if name=='batch' else 'batch',level=1 if name=='batch' else 2)
        add_metric('local_store_shortage_count','店均地采缺品SKU数',sum(not flag or sku in p0 for _,sku in shortage_pairs),store_count,flag,'local_store',level=4)
        add_metric('local_store_supply_count','店均地采供给SKU数',sum(not flag or sku in p0 for _,sku in local_pairs),store_count,flag,'local_store',level=4)
    for (identity,first,second,flag),skus in category.items():
        add_metric('category:'+identity+':'+first+':'+second,second,len(skus),len(scope[(identity,flag)][1]),flag,'batch_'+identity if first=='起批异常' else identity,dict(category1=first,category2=second,identity=identity),4)
    if p0_skus is not None:
        seed_empty_p0(supplier);seed_empty_p0(owner)
    rows=[]
    for (name,person,identity,flag),(n,d) in sorted(supplier.items()):
        if identity!='partner' or (flag and p0_skus is None):continue
        rows.append(dict(supplier=name,**supplier_identifiers(mapping,name),owner=person,identity=identity,numerator=len(n),denominator=len(d),rate=len(n)/len(d) if d else None,p0=flag))
    owners=[]
    for (person,identity,flag),(n,d) in sorted(owner.items()):
        if identity!='partner' or (flag and p0_skus is None):continue
        owners.append(dict(owner=person,identity=identity,numerator=len(n),denominator=len(d),rate=len(n)/len(d) if d else None,p0=flag))
    for f in files:
        stat=Path(f['path']).stat()
        if stat.st_size!=f['size'] or stat.st_mtime_ns!=f['mtime_ns']:raise ValueError('计算期间输入发生变化，结果未发布')
    return dict(business_date=inputs['business_date'],metrics=metrics,supplier_rows=rows,owner_rows=owners,details=paths,mapping=mapping,provenance=dict(files=files,rules=rules,business_date=inputs['business_date'],snapshot_date=inputs['snapshot_date'],mapping_date=inputs['mapping_date'],p0_month=inputs['business_date'][:7],p0_status='待清单' if p0_skus is None else '已提供',raw_p0_count=None if p0_skus is None else len(set(p0_skus)),effective_p0_count=None if p0_skus is None else len(p0),effective_master_count=len(effective),result_kind='新口径历史补算，非原日已发布结果',source_rows=scanned,valid_source_rows=valid,supply_unique_rows=len(seen),empty_store_local_rows=empty_store,store_count=store_count,elapsed_seconds=round(time.monotonic()-started,3),computed_at=datetime.now(timezone.utc).isoformat(),engine_version='shortage-20261029.1',engine_sources=[fingerprint(Path(__file__).with_name(name),'engine_source') for name in ('shortage.py','inputs.py','xlsx_reader.py')]))


def apply_srm(mapping,path,selected_date):
    """按业务日历史编号绑定；供应商名称为展示代号，XNS仅为业务编号。"""
    payload=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    start=datetime.fromisoformat(selected_date); end=start+timedelta(days=1)
    groups=defaultdict(list)
    for r in payload['tables']['srm_supplier_history']:
        begin=datetime.fromisoformat(r['valid_from'])
        finish=datetime.fromisoformat(r['valid_to']) if r.get('valid_to') else datetime.max
        if begin<end and finish>start:groups[r['supplier_no']].append((begin,finish,r))
    summaries={}; name_numbers=defaultdict(set)
    for number,versions in groups.items():
        versions.sort(key=lambda v:v[0]);covered=start;statuses=set()
        for begin,finish,r in versions:
            if begin>covered:break
            covered=max(covered,finish);statuses.add((r['cooperation_status'],r.get('deleted',0)))
        stable=covered>=end and len(statuses)==1
        names={r['supplier_name'] for _,_,r in versions}
        owners={str(r.get('responsible_person') or '').strip() for _,_,r in versions}
        owner=next(iter(owners)) if len(owners)==1 else ''
        # 员工编号没有已验证姓名对照时不冒充负责人姓名。
        if not owner or owner.isdecimal():owner='待匹配'
        row=versions[-1][2];live=any(not r.get('deleted',0) for _,_,r in versions)
        summaries[number]=dict(versions=versions,row=row,stable=stable,partner=stable and statuses=={(2,0)},owner=owner,name_stable=len(names)==1,live=live,owner_conflict=len(owners)>1)
        if live:
            for name in names:name_numbers[match_key(name)].add(number)
    by_no=defaultdict(list)
    for target in mapping['suppliers'].values():
        if target.get('supplier_no'):by_no[target['supplier_no']].append(target)
    audit=[]
    for number,info in summaries.items():
        row=info['row'];key=match_key(row['supplier_name']);targets=list(by_no.get(number,[]))
        conflicting_name=len(name_numbers[key])>1
        named=mapping['suppliers'].get(key)
        # 只有未绑定编号的清单名称可以按唯一有效主表名称补齐；绝不跨编号覆盖。
        if not targets and named and not named.get('supplier_no') and not conflicting_name and info['live']:
            targets=[named]
        if not targets and info['live'] and named is None:
            target=dict(supplier=row['supplier_name'],owner='待匹配',code='',supplier_no=number,source_sheet='SRM历史',source_row=0)
            mapping['suppliers'][key]=target;targets=[target]
        if not targets:continue
        for target in targets:
            ambiguous=target.get('ambiguous') or conflicting_name or not info['name_stable']
            target.update(supplier_no=number,supplier_id=row.get('supplier_id'),srm_supplier_name=row['supplier_name'])
            target['code']=row['supplier_name'] if info['live'] and not ambiguous else ''
            target['identity']='partner' if info['partner'] and not ambiguous else 'pending'
            historical_owner=info['owner']
            if historical_owner!='待匹配':
                target['owner']=historical_owner if not ambiguous else '待匹配'
                target['owner_evidence']='所选业务日SRM历史responsible_person'
            elif ambiguous or info['owner_conflict']:target['owner']='待匹配'
            if info['owner_conflict']:target['owner_conflict']=True
            # 历史负责人编号只能用同编号清单行明确的姓名关系补齐，原值保留可核查。
            target['srm_responsible_person']=[r.get('responsible_person') for _,_,r in info['versions']]
            target['cooperation_status']='全天合作中' if target['identity']=='partner' else '日内变化、删除、同名冲突或合作状态待核查'
            target['srm_evidence']=[dict(supplier_id=r.get('supplier_id'),supplier_no=number,supplier_name=r['supplier_name'],responsible_person=r.get('responsible_person'),version=r['version'],valid_from=r['valid_from'],valid_to=r.get('valid_to'),cooperation_status=r['cooperation_status'],deleted=r.get('deleted',0)) for _,_,r in info['versions']]
            if conflicting_name:target.update(ambiguous=True,srm_name_conflict_numbers=sorted(name_numbers[key]),owner='待匹配')
        if named is None and info['live'] and not conflicting_name and len({t.get('code') for t in targets})==1 and all(not t.get('ambiguous') for t in targets):
            legal=dict(targets[0]);legal.update(supplier=row['supplier_name'],source_sheet='SRM主表名称别名',source_row=0,alias_evidence_supplier_no=number)
            mapping['suppliers'][key]=legal
        audit.append(dict(supplier_no=number,stable_full_day=info['stable'],identity=targets[0]['identity']))
    for target in mapping['suppliers'].values():
        if 'srm_evidence' not in target:target['identity']='pending'
    normalize_code_groups(mapping['suppliers'])
    mapping.update(srm_history_path=str(Path(path).resolve()),srm_reference_date=selected_date,srm_status_audit=audit,srm_policy='仅使用业务日全天稳定历史；主键编号绑定，排除删除同名旧主体，同名多个有效主体待匹配；展示SRM supplier_name，历史负责人同版本解析。')


def reaggregate_identity(original,inputs,output_dir,progress=None):
    """从已保留事实另建归属修订，不重复读取GB原件，不覆盖首轮候选。"""
    import copy
    result=copy.deepcopy(original); output_dir=Path(output_dir).resolve();output_dir.mkdir(parents=True,exist_ok=True)
    mapping=load_mapping(inputs.get('mapping_path') or inputs['rules_path'],inputs['mapping_date'])
    if inputs.get('srm_history_path'):apply_srm(mapping,inputs['srm_history_path'],inputs['business_date'])
    batch_scope=defaultdict(set)
    scope=defaultdict(lambda:[set(),set()]);suppliers=defaultdict(lambda:[set(),set()]);owners=defaultdict(lambda:[set(),set()]);categories=defaultdict(set)
    for role,source in original['details'].items():
        if progress:progress('归属修订：'+role)
        destination=output_dir/(role+'.parquet')
        if destination.resolve()==Path(source).resolve():raise ValueError('归属修订不能覆盖原事实')
        writer=DetailWriter(destination)
        try:
            for batch in pq.ParquetFile(source).iter_batches(batch_size=50000):
                for row in batch.to_pylist():
                    m=mapping['suppliers'].get(match_key(row['供应商名称']))
                    row.update(supplier_code=m.get('supplier_no','') if m else '',supplier_no=m.get('supplier_no','') if m else '',supplier_id=str(m.get('supplier_id') or '') if m else '',supplier=(m.get('code') or m['supplier']) if m else row['供应商名称'],owner=m['owner'] if m else '待匹配',identity=m['identity'] if m else 'pending')
                    writer.add(row)
                    if role=='batch_shortage':
                        for flag in (False,True) if row['p0'] else (False,):
                            batch_scope[('batch_'+row['identity'],flag)].add(row['牵牛花sku'])
                            categories[(row['identity'],row['一级分类'],row['二级分类'],flag)].add(row['牵牛花sku'])
                        continue
                    if not role.startswith('web_'):continue
                    which=0 if role.endswith('shortage') else 1; sku=row['牵牛花sku']
                    for flag in (False,True) if row['p0'] else (False,):
                        identity=row['identity'];scope[(identity,flag)][which].add(sku)
                        suppliers[(row['supplier'],row['owner'],identity,flag)][which].add(sku)
                        owners[(row['owner'],identity,flag)][which].add(sku)
                        if which==0:categories[(identity,row['一级分类'],row['二级分类'],flag)].add(sku)
        finally:writer.close()
        result['details'][role]=str(destination)
    for metric in result['metrics']:
        flag=metric['p0'];base=metric['key'].removesuffix('_p0') if flag else metric['key']
        if flag and metric.get('parent') and not metric['parent'].endswith('_p0'):metric['parent']+='_p0'
        if base in ('local_store_shortage_count','local_store_supply_count'):metric['level']=4;metric['unit']='count'
        else:metric['unit']='rate'
        if base not in ('partner','link','pending','batch_partner','batch_link','batch_pending'):continue
        if base.startswith('batch_'):
            n=len(batch_scope[(base,flag)]);d=len(scope[(base.removeprefix('batch_'),flag)][1])
        else:n,d=map(len,scope[(base,flag)])
        missing=flag and original['provenance']['p0_status']=='待清单'
        metric.update(numerator=None if missing else n,denominator=None if missing else d,rate=None if missing or not d else n/d)
    result['metrics']=[m for m in result['metrics'] if not m['key'].startswith('category:')]
    for (identity,first,second,flag),skus in categories.items():
        d=len(scope[(identity,flag)][1]);n=len(skus)
        result['metrics'].append(dict(key='category:'+identity+':'+first+':'+second+('_p0' if flag else ''),label=second+('（P0）' if flag else ''),numerator=n,denominator=d,rate=n/d if d else None,p0=flag,level=4,parent=('batch_'+identity if first=='起批异常' else identity)+('_p0' if flag else ''),dimension=dict(category1=first,category2=second,identity=identity),unit='rate'))
    if original['provenance']['p0_status']!='待清单':
        seed_empty_p0(suppliers);seed_empty_p0(owners)
    result['supplier_rows']=[];result['owner_rows']=[]
    for (name,owner,identity,flag),(n,d) in sorted(suppliers.items()):
        if identity!='partner':continue
        result['supplier_rows'].append(dict(supplier=name,**supplier_identifiers(mapping,name),owner=owner,identity=identity,numerator=len(n),denominator=len(d),rate=len(n)/len(d) if d else None,p0=flag))
    for (owner,identity,flag),(n,d) in sorted(owners.items()):
        if identity!='partner':continue
        result['owner_rows'].append(dict(owner=owner,identity=identity,numerator=len(n),denominator=len(d),rate=len(n)/len(d) if d else None,p0=flag))
    result['mapping']=mapping
    result['provenance'].update(engine_version='shortage-20261029.1',revision_note='首轮尚未发布的补算候选已保留；按冲突待匹配及代号合并规则，从原事实另存归属修订。',reaggregated_from=original['details'],reaggregated_at=datetime.now(timezone.utc).isoformat(),engine_sources=[fingerprint(Path(__file__).with_name(name),'engine_source') for name in ('shortage.py','inputs.py','xlsx_reader.py')])
    return result


def normalize_code_groups(suppliers):
    groups=defaultdict(list)
    for item in suppliers.values():
        if item.get('code'):groups[(item['code'],item.get('supplier_no',''))].append(item)
    for items in groups.values():
        identities={item['identity'] for item in items};owners={item['owner'] for item in items}
        for item in items:
            if len(identities)>1:item['identity']='pending';item['code_identity_conflict']=True
            if len(owners)>1:item['owner']='待匹配'


def seed_empty_p0(groups):
    """名单已提供的真实无P0事实保留0/0，待清单不调用。"""
    for key in list(groups):
        if not key[-1]:groups.setdefault((*key[:-1],True),[set(),set()])


def supplier_identifiers(mapping,name):
    candidates=[v for v in mapping['suppliers'].values() if (v.get('code') or v['supplier'])==name and v['identity']=='partner']
    numbers={v.get('supplier_no','') for v in candidates}
    ids={str(v.get('supplier_id') or '') for v in candidates}
    number=next(iter(numbers)) if len(numbers)==1 else ''
    return dict(supplier_code=number,supplier_no=number,supplier_id=next(iter(ids)) if len(ids)==1 else '')
