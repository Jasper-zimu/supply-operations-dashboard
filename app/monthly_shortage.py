"""独立月缺品中立事实与冻结名单归并；不写日报、罚款或积分账。"""
from collections import Counter
from contextlib import closing
from datetime import date,timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile

from .inputs import fingerprint,validate_inputs
from .shortage import load_rules,match_key,WEB
from .storage import encode
from .xlsx_reader import iter_rows
from .assessment_data import month_bounds
from .automation import shanghai_clock

VERSION='monthly-shortage-20261102.1'
MERCHANT={'库存不足','sku不存在','sku信息不存在','起批量不为1'}

def _receipt(path):return Path(str(path)+'.receipt.json')

def _facts_hash(c):
    digest=sha256()
    for row in c.execute('SELECT kind,raw_supplier,sku,p0,evidence FROM facts ORDER BY kind,raw_supplier,sku'):
        digest.update(encode(list(row)).encode());digest.update(b'\n')
    return digest.hexdigest()

def _write_receipt(path,signature):
    with NamedTemporaryFile(suffix='.json',dir=path.parent,delete=False) as f:temp=Path(f.name)
    try:
        temp.write_text(encode(dict(sha256=fingerprint(path,'neutral_facts')['sha256'],signature=signature,version=VERSION)),encoding='utf-8')
        temp.replace(_receipt(path))
    finally:temp.unlink(missing_ok=True)

def _take_lock(output):
    handle=open(str(output)+'.lock','a+b')
    try:
        if os.fstat(handle.fileno()).st_size==0:handle.write(b'0');handle.flush()
        handle.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close();raise ValueError('该日中立事实正在准备，请勿重复启动') from None

def _release_lock(handle):
    try:
        handle.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(),fcntl.LOCK_UN)
    finally:handle.close()

def _read(path):
    path=Path(path).resolve()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as c:
        meta=json.loads(c.execute('SELECT payload FROM metadata').fetchone()[0])
        spec=meta.get('input_spec')
        if not isinstance(spec,dict) or sha256(encode(spec).encode()).hexdigest()!=meta['signature']:raise ValueError('中立事实来源签名不一致')
        if any(meta.get(k)!=v for k,v in spec.items()):raise ValueError('中立事实元数据与来源不一致')
        if _facts_hash(c)!=meta.get('content_sha256'):raise ValueError('中立事实内容指纹已变化')
        actual={kind:c.execute('SELECT COUNT(*) FROM facts WHERE kind=?',(kind,)).fetchone()[0] for kind in ('supply','shortage','batch','merchant')}
        if actual!=meta['counts']:raise ValueError('中立事实计数不一致')
    return meta

def prepare_day(inputs,output,p0_skus=None,progress=None):
    """只扫描一次计划和货源；按原名保存SKU集合，供应商身份留至月名单归并。"""
    a=validate_inputs({**inputs,'mapping_date':inputs['snapshot_date']})
    if a['business_date'][:7]!='2026-10':raise ValueError('本次统一规则授权仅适用于2026年10月独立月考核')
    output=Path(output).resolve();output.parent.mkdir(parents=True,exist_ok=True)
    files=[fingerprint(a[k+'_path'],k) for k in ('plan','master','supply','rules')]
    if files[-1]['sha256']!=inputs.get('rules_sha256'):raise ValueError('规则工作簿与批准指纹不一致')
    if inputs.get('master_sha256') and files[1]['sha256']!=inputs['master_sha256']:raise ValueError('主档与锁定指纹不一致')
    rules=load_rules(a['rules_path'])
    if len(rules)!=18:raise ValueError('本次月考核须使用批准的18条有序规则')
    rules_hash=sha256(encode(rules).encode()).hexdigest()
    if p0_skus is not None and not inputs.get('p0_version'):raise ValueError('提供P0名单时必须锁定有效P0版本')
    p0_values=None if p0_skus is None else sorted(set(map(str,p0_skus)))
    spec=dict(business_date=a['business_date'],snapshot_date=a['snapshot_date'],files=files,
              p0=p0_values,p0_sha256=None if p0_values is None else sha256(encode(p0_values).encode()).hexdigest(),p0_version=inputs.get('p0_version') if p0_values is not None else None,version=VERSION,
              engine_sha256=fingerprint(__file__,'engine')['sha256'],ordered_rules_sha256=rules_hash,
              engine_sources=[fingerprint(Path(__file__).with_name(n),'engine_source') for n in ('shortage.py','inputs.py','xlsx_reader.py','source_files.py')])
    signature=sha256(encode(spec).encode()).hexdigest()
    if output.exists():
        saved=_read(output)
        if saved['signature']!=signature:raise ValueError('已有中立事实来源不同，须另存版本，不可覆盖')
        _write_receipt(output,signature)
        return {**saved,'path':str(output),'reused':True}
    handle=_take_lock(output);temp=None
    try:
        if output.exists():raise ValueError('该日事实已由其他任务发布，请重新查询')
        effective={r['SKU编码'] for r in iter_rows(a['master_path'],required=['SKU编码','SKU商品标签'])
                   if r['SKU编码'] and not any(x in r['SKU商品标签'] for x in ('组合','淘汰','时令'))}
        if not effective:raise ValueError('有效主档SKU为空')
        p0=set(p0_values or ())&effective;winners={};batch={};counts=Counter()
        for r in iter_rows(a['plan_path'],required=['计划状态说明','供应商名称','供应来源','牵牛花sku'],optional=['门店编码','牵牛花门店编码','门店名称'],first=True):
            counts['plan_rows']+=1;sku=r['牵牛花sku'];description=r['计划状态说明']
            if sku not in effective or r['供应来源'].lower() not in WEB:continue
            if not any(k in r for k in ('门店编码','牵牛花门店编码','门店名称')):raise ValueError('计划缺少门店标识字段')
            extracted=re.search(r'sku【([^】]+)】',description,re.I)
            if '大于单品SKU阈值' in description and (not extracted or extracted[1].strip()!=sku):continue
            hit=next(((i,rule) for i,rule in enumerate(rules) if rule['关键词'] in description),None)
            if hit is None:continue
            priority,rule=hit;r={**r,'_priority':priority,'category1':rule['一级分类'],'category2':rule['二级分类'],'keyword':rule['关键词']}
            key=(r.get('门店编码') or r.get('牵牛花门店编码') or r.get('门店名称',''),sku)
            target=batch if rule['一级分类']=='起批异常' else winners
            if target is batch:key=(*key,rule['二级分类'])
            if key not in target or priority<target[key]['_priority']:target[key]=r
        with NamedTemporaryFile(suffix='.sqlite3',dir=output.parent,delete=False) as f:temp=Path(f.name)
        with closing(sqlite3.connect(temp)) as c,c:
            c.executescript('''CREATE TABLE facts(kind TEXT NOT NULL,raw_supplier TEXT NOT NULL,sku TEXT NOT NULL,p0 INTEGER NOT NULL,evidence TEXT NOT NULL,
                PRIMARY KEY(kind,raw_supplier,sku)); CREATE TABLE metadata(payload TEXT NOT NULL);
                CREATE TABLE supply_seen(sku TEXT,raw_supplier TEXT,spu TEXT,purchase_sku TEXT,PRIMARY KEY(sku,raw_supplier,spu,purchase_sku));''')
            def insert(kind,r):
                evidence={k:r.get(k) for k in ('_source_sheet','_source_row','_source_file','门店编码','门店名称','计划状态说明','category1','category2','keyword')}
                c.execute('INSERT OR IGNORE INTO facts VALUES (?,?,?,?,?)',(kind,r['供应商名称'],r['牵牛花sku'],int(r['牵牛花sku'] in p0),encode(evidence)))
            for kind,group in (('shortage',winners),('batch',batch)):
                for r in group.values():
                    insert(kind,r)
                    if r['category2'] in MERCHANT:insert('merchant',r)
            for r in iter_rows(a['supply_path'],required=['牵牛花sku','供应商名称','采购spu','采购sku','供应来源'],optional=['门店名称','门店编码','牵牛花门店编码'],skip=('未上线门店货源','无需处理','无需采购')):
                counts['supply_rows']+=1
                if counts['supply_rows']%100000==0 and progress:progress('月度中立供给已扫描'+str(counts['supply_rows'])+'行')
                if r['牵牛花sku'] not in effective:continue
                inserted=c.execute('INSERT OR IGNORE INTO supply_seen VALUES (?,?,?,?)',tuple(r[k] for k in ('牵牛花sku','供应商名称','采购spu','采购sku'))).rowcount
                if not inserted or r['供应来源'].lower() not in WEB:continue
                insert('supply',r)
            c.execute('DROP TABLE supply_seen')
            for record in files:
                stat=Path(record['path']).stat()
                if (stat.st_size,stat.st_mtime_ns)!=(record['size'],record['mtime_ns']):raise ValueError('准备期间输入发生变化')
            totals={kind:c.execute('SELECT COUNT(*) FROM facts WHERE kind=?',(kind,)).fetchone()[0] for kind in ('supply','shortage','batch','merchant')}
            meta={**spec,'input_spec':spec,'signature':signature,'content_sha256':_facts_hash(c),'counts':totals,'scan_counts':dict(counts),'mapping_applied':False,'p0_available':p0_skus is not None}
            c.execute('INSERT INTO metadata VALUES (?)',(encode(meta),))
        # SQLite包含来源和内容摘要，是唯一原子发布单元；侧车失败可由重试修复。
        temp.replace(output);temp=None;_write_receipt(output,signature)
        return {**meta,'path':str(output),'reused':False}
    finally:
        if temp is not None:temp.unlink(missing_ok=True);Path(str(temp)+'.json').unlink(missing_ok=True)
        _release_lock(handle)

def summarize_month(month,fact_paths,cohort_path,today=None):
    """冻结七日名单归并；结果仅为缺品候选，不能直接发布月报或入账。"""
    first,last,next_month=month_bounds(month);expected_mapping=next_month+timedelta(days=6)
    if month!='2026-10':raise ValueError('本次统一规则授权仅适用于2026年10月独立月考核')
    current=date.fromisoformat(today) if today else shanghai_clock().date()
    snapshot=json.loads(Path(cohort_path).read_text(encoding='utf-8'))
    if snapshot.get('snapshot_date')!=expected_mapping.isoformat() or current<expected_mapping:raise ValueError('须使用约定七日实际冻结的月度名单，不能以当前名单替代')
    if not snapshot.get('id') or not snapshot.get('cohort'):raise ValueError('月度名单缺少冻结编号或有效合作主体')
    cohort={};aliases={}
    for r in snapshot['cohort']:
        no=r.get('supplier_no')
        if not isinstance(no,str) or not no or no in cohort:raise ValueError('月度名单业务编号缺失或重复')
        cohort[no]=r
    for raw,no in snapshot['aliases'].items():
        key=match_key(raw)
        if key in aliases and aliases[key]!=no:raise ValueError('月度别名对应多个主体')
        aliases[key]=no
    expected={(first+timedelta(days=i)).isoformat() for i in range((last-first).days+1)}
    saved={};provenance=[]
    for path in fact_paths:
        meta=_read(path);business=meta['business_date']
        if business not in expected or business in saved:raise ValueError('中立事实日期重复或不属于考核月')
        if meta['version']!=VERSION:raise ValueError('中立事实引擎版本不匹配')
        saved[business]=(Path(path).resolve(),meta)
        provenance.append(dict(business_date=business,path=str(Path(path).resolve()),signature=meta['signature'],snapshot_date=meta['snapshot_date']))
    missing=sorted(expected-set(saved))
    base=dict(month=month,complete=not missing,missing_days=missing,version=VERSION,can_publish=False,points_posted=False,
              cohort=fingerprint(cohort_path,'monthly_cohort'),daily_contributions=sorted(provenance,key=lambda x:x['business_date']),supplier_rows=[])
    if missing:return base
    if len({meta['ordered_rules_sha256'] for _,meta in saved.values()})!=1:raise ValueError('月度各日关键词版本不一致')
    if len({meta['engine_sha256'] for _,meta in saved.values()})!=1:raise ValueError('月度各日事实引擎不一致，须明确统一版本')
    if len({meta.get('p0_version') for _,meta in saved.values()})!=1:raise ValueError('月度各日P0版本不一致')
    if len({meta.get('p0_sha256') for _,meta in saved.values()})!=1:raise ValueError('月度各日P0名单内容不一致')
    dependencies={encode(sorted((Path(x['path']).name,x['sha256']) for x in meta['engine_sources'])) for _,meta in saved.values()}
    if len(dependencies)!=1:raise ValueError('月度各日依赖引擎不一致')
    p0_available=all(meta['p0_available'] for _,meta in saved.values())
    unknown=set();totals=Counter()
    # 临时磁盘集合保证同日多别名归属同主体后再按SKU并集，不把别名行数相加。
    with NamedTemporaryFile(suffix='.sqlite3',delete=False) as f:temp=Path(f.name)
    try:
        with closing(sqlite3.connect(temp)) as target,target:
            target.execute('CREATE TABLE joined(business TEXT,no TEXT,sku TEXT,kind TEXT,p0 INTEGER,PRIMARY KEY(business,no,sku,kind))')
            for business,(path,meta) in sorted(saved.items()):
                with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as source:
                    for kind,raw,sku,flag in source.execute('SELECT kind,raw_supplier,sku,p0 FROM facts'):
                        no=aliases.get(match_key(raw))
                        if no not in cohort:unknown.add(raw);continue
                        target.execute('INSERT OR IGNORE INTO joined VALUES (?,?,?,?,?)',(business,no,sku,kind,flag))
            for no,kind,flag,count in target.execute('SELECT no,kind,p0,COUNT(*) FROM joined GROUP BY no,kind,p0'):
                totals[no,kind,False]+=count
                if flag:totals[no,kind,True]+=count
        for no,r in sorted(cohort.items()):
            for flag in (False,True):
                unavailable=flag and not p0_available
                denominator=totals[no,'supply',flag]
                n=totals[no,'shortage',flag];merchant=totals[no,'merchant',flag];batch=totals[no,'batch',flag]
                base['supplier_rows'].append(dict(supplier_no=no,supplier=r.get('supplier_name'),owner=r.get('owner'),p0=flag,
                    numerator=None if unavailable else n,denominator=None if unavailable else denominator,
                    rate=None if unavailable or not denominator else n/denominator,
                    merchant_numerator=None if unavailable else merchant,merchant_rate=None if unavailable or not denominator else merchant/denominator,
                    batch_numerator=None if unavailable else batch,status='待P0清单' if unavailable else '零分母' if not denominator else '独立月候选'))
        base.update(unmatched_or_outside_aliases=sorted(unknown),p0_available=p0_available)
        return base
    finally:temp.unlink(missing_ok=True)


def prepare_from_saved(result,output,expected_sources,ordered_rules_sha256,p0_version,*,p0_skus=None):
    """原源、规则、P0均一致时，复用保存的中立明细；不可复用时返回None。"""
    import pyarrow.parquet as pq
    data=result['data'];pro=data.get('provenance',{});paths=data.get('details',{})
    roles={'web_supply':'supply','web_shortage':'shortage','batch_shortage':'batch'}
    if result.get('metric')!='shortage' or pro.get('engine_version')!='shortage-20261029.1' or result.get('p0_version')!=p0_version:return None
    if p0_version is not None and p0_skus is None:return None
    original_engines={Path(x['path']).name:x['sha256'] for x in pro.get('engine_sources',[])}
    dependencies=[fingerprint(Path(__file__).with_name(n),'engine_source') for n in ('shortage.py','inputs.py','xlsx_reader.py','source_files.py')]
    if any(original_engines.get(Path(x['path']).name)!=x['sha256'] for x in dependencies if Path(x['path']).name!='source_files.py'):return None
    if expected_sources.get('plan',{}).get('sources') and pro.get('source_merge_engine',{}).get('sha256')!=dependencies[-1]['sha256']:return None
    business=result['business_date'];snapshot=(date.fromisoformat(business)+timedelta(days=1)).isoformat()
    if business[:7]!='2026-10':return None
    if pro.get('snapshot_date')!=snapshot or len(pro.get('rules',[]))!=18:return None
    if sha256(encode(pro['rules']).encode()).hexdigest()!=ordered_rules_sha256:return None
    original={x['role']:x for x in pro.get('files',[])}
    def hashes(record):return [x['sha256'] for x in record.get('sources',[])] or [record['sha256']]
    if any(role not in original or role not in expected_sources or hashes(original[role])!=hashes(expected_sources[role]) for role in ('plan','master','supply')):return None
    for role in roles:
        if not paths.get(role) or not Path(paths[role]).is_file():return None
        if not {'供应商名称','牵牛花sku','p0','二级分类'}<=set(pq.ParquetFile(paths[role]).schema_arrow.names):return None
    files=[fingerprint(paths[role],role) for role in roles]
    spec=dict(version=VERSION,business_date=business,snapshot_date=snapshot,files=files,
              source_result_id=result['id'],ordered_rules_sha256=ordered_rules_sha256,
              p0_version=p0_version,p0_sha256=None if p0_skus is None else sha256(encode(sorted(set(map(str,p0_skus)))) .encode()).hexdigest(),
              engine_sources=dependencies,engine_sha256=fingerprint(__file__,'engine')['sha256'])
    signature=sha256(encode(spec).encode()).hexdigest()
    output=Path(output).resolve();output.parent.mkdir(parents=True,exist_ok=True)
    if output.exists():
        saved=_read(output)
        if saved['signature']!=signature:raise ValueError('已有复用事实来源不同，请另存版本')
        _write_receipt(output,signature)
        return {**saved,'path':str(output),'reused':True}
    handle=_take_lock(output);temp=None
    try:
        if output.exists():raise ValueError('已有中立事实，请重新查询')
        with NamedTemporaryFile(suffix='.sqlite3',dir=output.parent,delete=False) as f:temp=Path(f.name)
        with closing(sqlite3.connect(temp)) as c,c:
            c.executescript('''CREATE TABLE facts(kind TEXT NOT NULL,raw_supplier TEXT NOT NULL,sku TEXT NOT NULL,p0 INTEGER NOT NULL,evidence TEXT NOT NULL,PRIMARY KEY(kind,raw_supplier,sku));CREATE TABLE metadata(payload TEXT NOT NULL);''')
            for role,kind in roles.items():
                file=pq.ParquetFile(paths[role])
                columns=[x for x in ('供应商名称','牵牛花sku','p0','二级分类','_source_row','_source_sheet','_source_file','计划状态说明') if x in file.schema_arrow.names]
                for batch in file.iter_batches(columns=columns,batch_size=50000):
                    for r in batch.to_pylist():
                        evidence=encode({k:v for k,v in r.items() if k not in ('p0','供应商名称','牵牛花sku')})
                        c.execute('INSERT OR IGNORE INTO facts VALUES (?,?,?,?,?)',(kind,r['供应商名称'],r['牵牛花sku'],int(r['p0']),evidence))
                        if kind!='supply' and r['二级分类'] in MERCHANT:
                            c.execute('INSERT OR IGNORE INTO facts VALUES (?,?,?,?,?)',('merchant',r['供应商名称'],r['牵牛花sku'],int(r['p0']),evidence))
            for record in files:
                stat=Path(record['path']).stat()
                if (stat.st_size,stat.st_mtime_ns)!=(record['size'],record['mtime_ns']):raise ValueError('复用期间保存明细已变化')
            totals={kind:c.execute('SELECT COUNT(*) FROM facts WHERE kind=?',(kind,)).fetchone()[0] for kind in ('supply','shortage','batch','merchant')}
            meta={**spec,'input_spec':spec,'signature':signature,'content_sha256':_facts_hash(c),'counts':totals,'mapping_applied':False,'p0_available':p0_version is not None,'reused_saved_details':True}
            c.execute('INSERT INTO metadata VALUES (?)',(encode(meta),))
        temp.replace(output);temp=None;_write_receipt(output,signature)
        return {**meta,'path':str(output),'reused':False}
    finally:
        if temp is not None:temp.unlink(missing_ok=True);Path(str(temp)+'.json').unlink(missing_ok=True)
        _release_lock(handle)
