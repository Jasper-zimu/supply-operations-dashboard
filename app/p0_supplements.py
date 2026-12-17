"""按原保存事实补充月P0切片；整体指标及历史归属保持原值。"""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from .storage import encode


def digest(data):
    return sha256(encode(data).encode('utf-8')).hexdigest()


def apply_supplement(data, folder, result_id):
    path=Path(folder)/'p0_supplements'/(result_id+'.json')
    if not path.is_file():return data
    s=json.loads(path.read_text(encoding='utf-8'))
    if s.get('source_result_id')!=result_id or s.get('source_hash')!=digest(data):return data
    result=deepcopy(data)
    for key in ('metrics','supplier_rows','owner_rows'):
        result[key]=[r for r in data.get(key,[]) if not r.get('p0')]+s[key]
    result['details']=s['details']
    result['provenance'].update(p0_status='已提供',p0_version=s['p0_version'],p0_month=s['month'],raw_p0_count=s['count'],p0_supplement_of=result_id)
    return result


def save_supplement(folder, result_id, supplement):
    path=Path(folder)/'p0_supplements'/(result_id+'.json');path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp');tmp.write_text(encode(supplement),encoding='utf-8');tmp.replace(path)


def build_supplement(result_id, metric, data, p0, folder):
    if p0['month']!=data['business_date'][:7]:raise ValueError('P0清单月份与业务日期不一致')
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    skus=pa.array(p0['skus'],type=pa.string());details={}
    scope=defaultdict(lambda:[set(),set()]);batch=defaultdict(set);categories=defaultdict(set)
    sup=defaultdict(lambda:[set(),set()]);own=defaultdict(lambda:[set(),set()])
    counters=defaultdict(lambda:[0,0]);sup_counts=defaultdict(lambda:[0,0]);own_counts=defaultdict(lambda:[0,0])
    money=defaultdict(Decimal);sup_money=defaultdict(Decimal);own_money=defaultdict(Decimal)
    local_pairs=set();local_short=set();stores=set()
    for role,path in data.get('details',{}).items():
        table=pq.read_table(path)
        sku='牵牛花sku' if metric=='shortage' else 'mtSku' if metric=='timeliness' else 'sku'
        if sku not in table.column_names:
            details[role]=path;continue
        flags=pc.is_in(table[sku],value_set=skus)
        table=table.set_column(table.schema.get_field_index('p0'),'p0',flags)
        target=folder/(role+'.parquet');pq.write_table(table,target,compression='zstd');details[role]=str(target.resolve())
        if metric=='shortage':
            # 店均分母沿用原保存的门店范围。
            if role=='local_supply':
                for r in table.select([c for c in ('门店名称','牵牛花sku') if c in table.column_names]).to_pylist():
                    store=str(r.get('门店名称','')).strip().replace(' ','').replace('　','').replace('（','(').replace('）',')')
                    if store:stores.add(store)
            cols=[c for c in ('牵牛花sku','identity','supplier','owner','supplier_no','一级分类','二级分类','门店名称') if c in table.column_names]
        elif metric=='timeliness':cols=[c for c in ('mtSku','identity','supplier','owner','supplier_no','备注状态') if c in table.column_names]
        else:cols=[c for c in ('sku','identity','supplier','owner','supplier_no','included','amount','channel') if c in table.column_names]
        for r in table.filter(flags).select(cols).to_pylist():
            identity=r.get('identity','pending');supplier=(r.get('supplier',''),r.get('owner',''),identity);owner=(r.get('owner',''),identity)
            if metric=='shortage':
                code=r['牵牛花sku']
                if role=='batch_shortage':
                    for k in ('batch','batch_'+identity):batch[k].add(code)
                    categories[(identity,r.get('一级分类',''),r.get('二级分类',''))].add(code);continue
                which=0 if role.endswith('shortage') else 1;channel='web' if role.startswith('web_') else 'local'
                for k in ('total',channel,*([identity] if channel=='web' else [])):scope[k][which].add(code)
                if channel=='web':
                    sup[supplier][which].add(code);own[owner][which].add(code)
                    if which==0:categories[(identity,r.get('一级分类',''),r.get('二级分类',''))].add(code)
                else:
                    store=str(r.get('门店名称','')).strip().replace(' ','').replace('　','').replace('（','(').replace('）',')')
                    if store:(local_short if which==0 else local_pairs).add((store,code))
            elif metric=='timeliness' and role=='timeliness_orders':
                n=int(r['备注状态']=='准时发货')
                for k in ('timeliness',identity):counters[k][0]+=n;counters[k][1]+=1
                sup_counts[supplier][0]+=n;sup_counts[supplier][1]+=1;own_counts[owner][0]+=n;own_counts[owner][1]+=1
            elif metric=='procurement' and role=='procurement' and r['included']:
                amount=Decimal(r['amount']);web=r['channel']=='web'
                for k in ('procurement',r['channel'],*([identity] if web else [])):money[k]+=amount
                if web:sup_money[supplier]+=amount;own_money[owner]+=amount
    metrics=[]
    roots=('total','web','partner','link','pending','local','local_store','batch','batch_partner','batch_link','batch_pending','local_store_shortage_count','local_store_supply_count') if metric=='shortage' else ('timeliness','partner','link','pending') if metric=='timeliness' else ('procurement','web','local','partner','link','pending')
    templates={m['key']:m for m in data.get('metrics',[])}
    def point(key,n=0,d=0,**extra):
        base=deepcopy(templates.get(key+'_p0',templates.get(key,dict(label=key,level=1,parent=None,dimension={}))))
        base.update(key=key+'_p0',p0=True,numerator=n,denominator=d,rate=n/d if d else None,unit='rate',**extra);return base
    for key in roots:
        if metric=='procurement':m=point(key,None,None,amount=str(money[key]),share=str(money[key]/money['procurement']) if money['procurement'] else None);m['unit']='money'
        elif metric=='timeliness':m=point(key,*counters[key])
        elif key.startswith('batch'):m=point(key,len(batch[key]),len(scope['web' if key=='batch' else key.removeprefix('batch_')][1]))
        elif key.startswith('local_store'):
            # local_supply已按四字段跨店去重，无法由此恢复门店SKU分母。
            # 完整local_shortage仍可计算店均缺品数；其他门店口径保持待计算。
            n,d=(len(local_short),data.get('provenance',{}).get('store_count',0)) if key=='local_store_shortage_count' else (None,None)
            m=point(key,n,d)
            if key!='local_store':m['unit']='count'
        else:m=point(key,*map(len,scope[key]))
        metrics.append(m)
    for (identity,first,second),codes in categories.items():
        key='category:'+identity+':'+first+':'+second
        metrics.append(point(key,len(codes),len(scope[identity][1]),label=second+'（P0）',parent=('batch_'+identity if first=='起批异常' else identity)+'_p0',level=4,dimension=dict(identity=identity,category1=first,category2=second)))
    def grouped(role):
        source=data.get(role,[]);keys={((r.get('supplier',''),r.get('owner',''),r.get('identity','')) if role=='supplier_rows' else (r.get('owner',''),r.get('identity',''))) for r in source if not r.get('p0')}
        groups=(sup if role=='supplier_rows' else own) if metric=='shortage' else (sup_counts if role=='supplier_rows' else own_counts)
        amounts=sup_money if role=='supplier_rows' else own_money;rows=[]
        for key in sorted(keys):
            if key[-1]!='partner':continue
            template=next((r for r in source if not r.get('p0') and ((r.get('supplier',''),r.get('owner',''),r.get('identity','')) if role=='supplier_rows' else (r.get('owner',''),r.get('identity','')))==key),{})
            r=deepcopy(template);r['p0']=True
            if metric=='procurement':r.update(amount=str(amounts[key]),numerator=None,denominator=None,rate=None)
            else:
                n,d=map(len,groups[key]) if metric=='shortage' else groups[key];r.update(numerator=n,denominator=d,rate=n/d if d else None)
            rows.append(r)
        return rows
    return dict(source_result_id=result_id,source_hash=digest(data),p0_version=p0['id'],month=p0['month'],count=len(p0['skus']),metrics=metrics,supplier_rows=grouped('supplier_rows'),owner_rows=grouped('owner_rows'),details=details,note='仅按原保存事实补充P0；地采门店供给事实已跨店去重，地采P0店均供给数及店均缺品率不推算。')
