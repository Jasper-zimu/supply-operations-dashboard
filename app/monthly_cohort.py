"""独立月实际七日名单与十日对照名单；原始只读快照及别名依据一并冻结。"""
from datetime import date,datetime,timedelta,timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .assessment_data import month_bounds
from .automation import shanghai_clock
from .inputs import fingerprint
from .monthly_shortage import _take_lock,_release_lock
from .shortage import match_key
from .storage import encode
from .cohort_aliases import resolve_latest_aliases

VERSION='monthly-cohort-20261111.1'
READABLE_VERSIONS={VERSION,'monthly-cohort-20261102.1'}
SH=timezone(timedelta(hours=8))

def _due(month,purpose):
    if purpose not in ('primary','comparison','review'):raise ValueError('月名单用途无效')
    return month_bounds(month)[2]+timedelta(days={'primary':6,'comparison':9,'review':2}[purpose])

def _atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(suffix='.json',dir=path.parent,delete=False) as f:temp=Path(f.name)
    try:temp.write_text(encode(value),encoding='utf-8');temp.replace(path)
    finally:temp.unlink(missing_ok=True)

def read_cohort(path):
    r=json.loads(Path(path).read_text(encoding='utf-8'));identity=r.get('id');body={k:v for k,v in r.items() if k!='id'}
    if r.get('version') not in READABLE_VERSIONS or identity!=sha256(encode(body).encode()).hexdigest():raise ValueError('冻结名单内容或版本已变化')
    source=r['source'];actual=fingerprint(source['path'],'srm_snapshot')
    if actual['sha256']!=source['sha256'] or actual['size']!=source['size']:raise ValueError('冻结名单原始来源已变化')
    return r

def freeze_cohort(month,snapshot,target,*,purpose,today=None):
    due=_due(month,purpose);current=date.fromisoformat(today) if today else shanghai_clock().date()
    snapshot=json.loads(json.dumps(snapshot,ensure_ascii=False,default=str))
    if current<due or snapshot.get('read_only') is not True:raise ValueError('尚未到名单观察日，或来源不是只读快照')
    try:start=datetime.fromisoformat(snapshot['captured_start']);end=datetime.fromisoformat(snapshot['captured_end'])
    except (KeyError,ValueError,TypeError):raise ValueError('SRM快照缺少实际读取起止时点')
    if start.tzinfo is None or end.tzinfo is None or start>end:raise ValueError('SRM来源实际起止时点无效')
    start_day=start.astimezone(SH).date();end_day=end.astimezone(SH).date()
    if purpose=='review':
        if start_day<due or end_day>current:raise ValueError('复核名单须使用次月3日起已成熟且不晚于今日的实际来源')
    elif start_day!=due or end_day!=due:raise ValueError('SRM来源实际时点不属于约定观察日，不能借用其他日期')
    if any(not isinstance(snapshot.get(k),list) or not snapshot[k] for k in ('suppliers','points','history')):raise ValueError('SRM主体、关系或完整历史为空')
    target=Path(target).resolve();target.parent.mkdir(parents=True,exist_ok=True);source_hash=sha256(encode(snapshot).encode()).hexdigest()
    if target.exists():
        old=read_cohort(target)
        if old['month']!=month or old['purpose']!=purpose or old['source']['sha256']!=source_hash:raise ValueError('名单已冻结，不能用新读取覆盖旧版')
        return old
    masters={};numbers=set();cohort=[];scores={}
    aliases={}
    def candidate(mapping,key,no,priority):
        if not key:return
        previous=mapping.get(key)
        if previous is None or previous[0]<priority:mapping[key]=(priority,{no})
        elif previous[0]==priority:previous[1].add(no)
    def alias(raw,no,priority):candidate(aliases,match_key(raw),no,priority)
    for r in snapshot['suppliers']:
        sid=str(r.get('supplier_id') or '').strip();no=str(r.get('supplier_no') or '').strip();name=str(r.get('supplier_name') or '').strip()
        if not sid or not no or not name or sid in masters or no in numbers:raise ValueError('SRM主体编号、名称缺失或重复')
        masters[sid]=r;numbers.add(no);candidate(scores,name,no,2);alias(name,no,2)
        if r.get('cooperation_status')==2 and r.get('deleted')==0:cohort.append(dict(supplier_id=sid,supplier_no=no,supplier_name=name,owner=r.get('responsible_person')))
    if not cohort:raise ValueError('观察日合作主体为空，不能发布空名单')
    for r in snapshot['history']:
        no=str(r.get('supplier_no') or '').strip();name=str(r.get('supplier_name') or '').strip()
        if not no or not name:raise ValueError('SRM历史缺少稳定业务编号或名称')
        candidate(scores,name,no,1);alias(name,no,1)
    orphaned=[];active_orphaned=set();active={r['supplier_no'] for r in cohort}
    for r in snapshot['points']:
        name=str(r.get('supply_point_name') or '').strip();master=masters.get(str(r.get('supplier_id') or '').strip())
        if not name:continue
        if not master:
            orphaned.append(name)
            if r.get('status')==2 and r.get('deleted')==0:active_orphaned.add(match_key(name))
            old=aliases.get(match_key(name))
            if r.get('status')==2 and r.get('deleted')==0 and old and active.intersection(old[1]):raise ValueError('孤立活跃供给点与有效主体别名冲突，不能用空编号覆盖：'+name)
        no=str(master['supplier_no']) if master else ''
        alias(name,no,3 if r.get('status')==2 and r.get('deleted')==0 else 0)
    if any(active.intersection(aliases[name][1]) for name in active_orphaned):raise ValueError('孤立活跃供给点与有效主体别名冲突，不能猜测归属')
    resolved,ambiguous,excluded=resolve_latest_aliases(aliases,active)
    score_aliases,score_conflicts,score_excluded=resolve_latest_aliases(scores,active)
    conflicts=[name for name,ids in ambiguous.items() if active.intersection(ids)]
    if conflicts:raise ValueError('活跃主体供应商别名冲突，不能猜测归属：'+'、'.join(sorted(conflicts)[:10]))
    body=dict(month=month,purpose=purpose,snapshot_date=(end_day if purpose=='review' else due).isoformat(),captured_start=snapshot['captured_start'],captured_end=snapshot['captured_end'],
        cohort=sorted(cohort,key=lambda r:r['supplier_no']),aliases=dict(sorted(resolved.items())),
        score_aliases=dict(sorted(score_aliases.items())),excluded_inactive_aliases=excluded,excluded_inactive_score_aliases=score_excluded,
        score_alias_conflicts=score_conflicts,outside_alias_conflicts=ambiguous,orphaned_points=sorted(set(orphaned)),
        version=VERSION,notice=('按实际读取日期冻结的复核名单，不冒充正式七日观察来源。' if purpose=='review' else '实际观察日只读一致性快照；当前供给点关系优先，唯一历史别名补充。十日名单仅用于独立影响分析。'))
    handle=_take_lock(target)
    try:
        if target.exists():raise ValueError('名单已由其他任务冻结，请重新读取')
        source=target.parent/'sources'/(source_hash+'.json')
        if source.exists():
            if fingerprint(source,'snapshot')['sha256']!=source_hash:raise ValueError('同名SRM原始来源已变化')
        else:_atomic(source,snapshot)
        body['source']=fingerprint(source,'srm_snapshot');body['id']=sha256(encode(body).encode()).hexdigest()
        _atomic(target,body)
        return body
    finally:_release_lock(handle)

def acquire_cohort(month,purpose,config,target):
    """仅约定当天从SRM获取；网页不接收自填名单或伪造读取日期。"""
    due=_due(month,purpose)
    if Path(target).exists():
        old=read_cohort(target)
        if old['month']!=month or old['purpose']!=purpose or (purpose!='review' and old['snapshot_date']!=due.isoformat()):raise ValueError('已有冻结名单用途或月份不匹配')
        return old
    if (purpose=='review' and shanghai_clock().date()<due) or (purpose!='review' and shanghai_clock().date()!=due):raise ValueError('只能在约定观察日读取新名单；复核须待次月3日起成熟，不能借用今日名单')
    from .remote_sources import srm_credentials,srm_connection
    from psycopg2 import sql
    from psycopg2.extras import RealDictCursor
    pg=srm_credentials(config['workbench_root']);start=shanghai_clock().isoformat()
    with srm_connection(pg,Path(target).parent/'connection') as con,con.cursor(cursor_factory=RealDictCursor) as c:
        schema=sql.Identifier(pg.get('schema','srm'))
        c.execute(sql.SQL('SELECT supplier_id,supplier_no,supplier_name,responsible_person,cooperation_status,deleted FROM {}.srm_supplier').format(schema));suppliers=[dict(r) for r in c.fetchall()]
        c.execute(sql.SQL('SELECT supply_point_name,supplier_id,status,deleted FROM {}.srm_supply_point').format(schema));points=[dict(r) for r in c.fetchall()]
        c.execute(sql.SQL('SELECT supplier_id,supplier_no,supplier_name,cooperation_status,deleted,responsible_person,version,valid_from,valid_to FROM {}.srm_supplier_history').format(schema));history=[dict(r) for r in c.fetchall()]
    return freeze_cohort(month,dict(read_only=True,captured_start=start,captured_end=shanghai_clock().isoformat(),suppliers=suppliers,points=points,history=history),target,purpose=purpose)
