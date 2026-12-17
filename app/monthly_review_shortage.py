"""最新名单复核归并独立于冻结事实引擎，保留已认证31天事实的源码指纹。"""
from collections import Counter
from contextlib import closing
from datetime import date,timedelta
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from . import monthly_shortage as facts
from .monthly_orders import _cohort
from .inputs import fingerprint
from .shortage import match_key
from .storage import encode
from .assessment_data import month_bounds
from .automation import shanghai_clock

VERSION='monthly-review-shortage-20261111.1'

# 正式归并仍调用原引擎；复核段保留同一事实完整性和SKU并集校验，
# 避免仅为新增名单用途修改已冻结中立事实引擎的整文件签名。
def summarize_month(month,fact_paths,cohort_path,today=None):
    """读取已认证中立事实，只按真实冻结复核名单重新归并。"""
    first,last,next_month=month_bounds(month);expected_mapping=next_month+timedelta(days=6)
    if month!='2026-10':raise ValueError('本次统一规则授权仅适用于2026年10月独立月考核')
    current=date.fromisoformat(today) if today else shanghai_clock().date()
    snapshot,_,_=_cohort(cohort_path,month,current)
    if snapshot.get('purpose')!='review':return facts.summarize_month(month,fact_paths,cohort_path,today=today)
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
        meta=facts._read(path);business=meta['business_date']
        if business not in expected or business in saved:raise ValueError('中立事实日期重复或不属于考核月')
        if meta['version']!=facts.VERSION:raise ValueError('中立事实引擎版本不匹配')
        saved[business]=(Path(path).resolve(),meta)
        provenance.append(dict(business_date=business,path=str(Path(path).resolve()),signature=meta['signature'],snapshot_date=meta['snapshot_date']))
    missing=sorted(expected-set(saved))
    base=dict(month=month,complete=not missing,missing_days=missing,version=facts.VERSION,review_only=True,review_engine_version=VERSION,review_engine=fingerprint(__file__,'review_engine'),can_publish=False,points_posted=False,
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

