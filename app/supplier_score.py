"""看板本地事实的只读考核投影；日周月共用年度流水。"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import threading
from uuid import uuid4

from .automation import shanghai_clock
from .scoring_policy import START, RULE_VERSION, week_start, project_supplier, combine_external
from .score_monthly import START as FEEDBACK_START
from .storage import encode

METRICS=('shortage','late')
LABELS={'shortage':'商责缺品','late':'48H准时发货','refund':'商责售后','feedback':'商品负反馈'}


def robot_ledger_path():
    if os.environ.get('REPORT_ROBOT_LEDGER_PATH'):return Path(os.environ['REPORT_ROBOT_LEDGER_PATH'])
    return Path(os.environ.get('PROGRAMDATA',str(Path.home()/'AppData/Local')))/'日常工作台/报表机器人/积分台账.sqlite'


def read_robot(path):
    path=Path(path)
    if not path.is_file():return [],{}
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10) as c:
        c.execute('PRAGMA query_only=ON');c.execute('BEGIN')
        meta=dict(c.execute('select key,value from meta'))
        rows=c.execute('select metric,day,body from batches where day>=? order by day,metric',(week_start(START).isoformat(),)).fetchall()
    return [(m,date.fromisoformat(day),json.loads(body)) for m,day,body in rows],meta


def _has(c,table):
    return c.execute("select 1 from sqlite_master where type='table' and name=?",(table,)).fetchone() is not None


def catalogue(c,asof=None):
    """优先使用最近保存的合作归属，不通过名称猜测合并不同业务编号。"""
    roster={};aliases=defaultdict(set)
    if _has(c,'results') and _has(c,'mappings'):
        extra=' and r.business_date<=?' if asof else ''
        row=c.execute("select m.payload from results r join mappings m on m.id=r.mapping_version where r.metric='shortage'"+extra+" order by r.business_date desc,r.revision asc limit 1",(asof,) if asof else ()).fetchone()
        mapping=json.loads(row[0]) if row else {}
        for key,value in mapping.get('suppliers',{}).items():
            no=str(value.get('supplier_no') or '').strip()
            if not no or value.get('identity')!='partner':continue
            name=str(value.get('code') or value.get('supplier') or key).strip()
            roster.setdefault(no,dict(supplier_no=no,supplier=name,owner=str(value.get('owner') or ''),aliases=set()))
            for alias in (key,value.get('supplier'),value.get('code'),no):
                if alias:aliases[str(alias).strip()].add(no);roster[no]['aliases'].add(str(alias).strip())
    if not asof:
        from .supplier_directory import load_directory
        db_file=c.execute('PRAGMA database_list').fetchone()[2]
        directory=load_directory(Path(db_file).parent) if db_file else None
        if directory:
            for member in directory.members():
                no=member['supplier_no'];name=member['supplier_name']
                old=roster.setdefault(no,dict(supplier_no=no,supplier=name,owner=member['owner'],aliases=set()))
                old.update(supplier=name,owner=member['owner'])
                for alias in (no,name):aliases[alias].add(no);old['aliases'].add(alias)
    # 代号同名不能覆盖业务编号；唯一店铺别名仍可归属，同名裸文本保持未匹配。
    by_name=defaultdict(list)
    for no,member in roster.items():by_name[member['supplier']].append(no)
    for name,numbers in by_name.items():
        if len(numbers)>1:
            for no in numbers:
                roster[no]['supplier']=name+'（'+no+'）'
                aliases[roster[no]['supplier']].add(no)
    return roster,aliases


def _manual(c):
    if not _has(c,'special_score_events'):return []
    c.row_factory=sqlite3.Row
    return [{k:r[k] for k in r.keys() if k!='request_payload'} for r in c.execute('select * from special_score_events order by rowid')]


def active_manual(rows):
    cancelled={r['target_id'] for r in rows if r['action']=='void'}
    return [r for r in rows if r['action']=='record' and r['id'] not in cancelled]


def supplier_aliases(roster,aliases):
    return {alias:roster[next(iter(ids))]['supplier'] for alias,ids in aliases.items() if len(ids)==1}


def _feedback(c,roster,aliases,*,strict=False):
    if not _has(c,'feedback_versions'):return []
    output=[]
    query="""select id,start,end,payload from feedback_versions f where kind='period' and revision=(select max(x.revision) from feedback_versions x where x.kind=f.kind and x.start=f.start and x.end=f.end) order by end,start"""
    selected={}
    for identity,start,end,raw in c.execute(query):
        first,last=date.fromisoformat(start),date.fromisoformat(end)
        monday=week_start(first)
        if last<FEEDBACK_START or first not in (monday,max(FEEDBACK_START,monday)) or monday+timedelta(days=6)!=last:continue
        selected.setdefault(monday,(identity,start,end,raw))
    for monday,(identity,start,end,raw) in selected.items():
        payload=json.loads(raw)
        historical,historical_aliases=catalogue(c,asof=end)
        for r in payload['scores']:
            ids=historical_aliases.get(r['code'],set()) or aliases.get(r['code'],set())
            if len(ids)!=1:
                if strict:raise ValueError('负反馈供应商未唯一匹配：'+r['code'])
                continue
            no=next(iter(ids));details=[]
            if no not in roster:
                roster[no]=historical[no]
            for alias,values in historical_aliases.items():
                if no in values:aliases[alias].add(no)
            for item in payload['examples']:
                if item['code']!=r['code']:continue
                v=item['raw'];details.append(dict(product=str(v.get('商品名称') or ''),spu=str(v.get('SPU') or ''),content=str(v.get('反馈内容') or '')))
            output.append(dict(id=identity+':'+no,supplier=roster[no]['supplier'],supplier_no=no,week_start=monday.isoformat(),score=r['score'],details=details,start=start,end=end))
    return output


def validate_feedback_suppliers(data,store):
    with store.connect() as c:roster,aliases=catalogue(c)
    matched=[]
    for r in data['scores']:
        ids=aliases.get(r['code'],set())
        if len(ids)!=1:raise ValueError('供应商代号未唯一匹配合作主体，请核对：'+r['code'])
        matched.append(next(iter(ids)))
    if len(matched)!=len(set(matched)):raise ValueError('同一供应商主体存在多个评分，不能重复入账')


def sync_external(store,robot_path=None):
    path=Path(robot_path) if robot_path else robot_ledger_path()
    with store.connect() as c:
        roster,aliases=catalogue(c);manual=active_manual(_manual(c));feedback=_feedback(c,roster,aliases,strict=True)
    payload=dict(rule_version=RULE_VERSION,start=START.isoformat(),supplier_aliases=supplier_aliases(roster,aliases),manual=[dict(id=r['id'],supplier=roster.get(r['supplier_no'],{}).get('supplier',r['supplier_name']),supplier_no=r['supplier_no'],assessment_date=r['assessment_date'],points_delta=r['points_delta'],reason=r['reason']) for r in manual if r['kind']=='points'],feedback=feedback)
    path.parent.mkdir(parents=True,exist_ok=True);target=path.with_name('看板补充事件.json');temporary=target.with_name(target.name+'.'+uuid4().hex+'.tmp')
    content=encode(payload)
    if not target.is_file() or target.read_text(encoding='utf-8')!=content:
        try:temporary.write_text(content,encoding='utf-8');temporary.replace(target)
        finally:temporary.unlink(missing_ok=True)
    return payload


class ScoreSync:
    """共享事件可从不可变台账重建，启动及每分钟重试，失败不丢已保存录入。"""
    def __init__(self,store,path_provider,interval=60,enabled=True):
        self.store=store;self.path_provider=path_provider;self.interval=interval
        self.stop=threading.Event();self.thread=None;self.lock=threading.Lock()
        self.status='等待同步'
        self.enabled=enabled

    def once(self):
        if not self.enabled:
            self.status='机器人同步待确认';return None
        with self.lock:
            try:
                value=sync_external(self.store,self.path_provider());self.status='已同步机器人';return value
            except (OSError,ValueError,sqlite3.Error):
                self.status='待同步';raise

    def start(self):
        def loop():
            while not self.stop.is_set():
                try:self.once()
                except (OSError,ValueError,sqlite3.Error):pass
                if self.stop.wait(self.interval):break
        self.thread=threading.Thread(target=loop,daemon=True,name='考核补充事件同步');self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(5)



def read_local_facts(data_dir,asof=None):
    from .score_facts import read_local_facts as read
    return read(data_dir,asof=asof)


class LocalScoreSync:
    """只更新看板本地事实；与机器人路径及旧同步配置完全隔离。"""
    def __init__(self,store,interval=60):
        self.store=store;self.interval=interval;self.stop=threading.Event()
        self.thread=None;self.lock=threading.Lock();self.status='等待本地事实更新'

    def once(self):
        from .score_facts import refresh_local_facts
        with self.lock:
            try:
                result=refresh_local_facts(self.store)
                self.status='本地事实已更新' if result.get('status')=='current' else '本地来源待齐'
                return result
            except Exception:
                self.status='本地事实待重试';raise

    def start(self):
        if self.thread and self.thread.is_alive():return
        def loop():
            while not self.stop.is_set():
                try:self.once()
                except Exception:pass
                if self.stop.wait(self.interval):break
        self.thread=threading.Thread(target=loop,daemon=True,name='看板本地积分事实更新');self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(5)

def fine_for_rate(metric,rate,basis):
    if rate is None:return None
    r=Decimal(str(rate))
    if metric=='shortage':factor=Decimal(0) if r<=Decimal('.01') else Decimal('.0025') if r<=Decimal('.03') else Decimal('.005') if r<=Decimal('.05') else Decimal('.01')
    elif metric=='late':factor=Decimal(0) if r>=Decimal('.995') else Decimal('.1')
    elif metric=='refund':factor=Decimal(0) if r<=Decimal('.005') else Decimal('.1')
    else:raise ValueError('未知违约金指标')
    if not factor:return '0.00'
    if basis is None:return None
    amount=Decimal(str(basis))
    if not amount.is_finite() or amount<0:raise ValueError('违约金金额依据须为非负有限数值')
    return str((amount*factor).quantize(Decimal('.01'),rounding=ROUND_HALF_UP))


def _sum(values):
    return sum((Decimal(str(v)) for v in values),Decimal(0))


def _business_dates(records):
    values=set()
    for r in records:
        raw=r.get('business_date')
        if not isinstance(raw,str) or len(raw)!=10:continue
        try:
            if date.fromisoformat(raw).isoformat()==raw:values.add(raw)
        except ValueError:continue
    return sorted(values)


def _safe(value):
    """公开展示文字，不输出路径、链接或控制字符。"""
    from .lan_snapshot import _text
    text=str(value or '')[:500]
    return _text(text) or '内容仅在本机核查'


def _settings(folder):
    path=Path(folder)/'supplier_score/settings.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


def _procurement(c):
    out=defaultdict(dict)
    if not _has(c,'results'):return out
    for day,raw in c.execute("select business_date,data from results r where metric='procurement' and business_date>=? and revision=(select min(revision) from results x where x.metric=r.metric and x.business_date=r.business_date)",((START-timedelta(days=1)).isoformat(),)):
        assessment=(date.fromisoformat(day)+timedelta(days=1)).isoformat()
        for r in json.loads(raw).get('supplier_rows',[]):
            if r.get('p0') or r.get('identity')!='partner' or not r.get('supplier_no') or r.get('amount') is None:continue
            no=r['supplier_no'];out[assessment][no]=out[assessment].get(no,Decimal(0))+Decimal(r['amount'])
    return out


def build_score_snapshot(db_path,today=None,robot_path=None,fine_mode=None):
    from .supplier_directory import load_directory,project_score
    directory=load_directory(Path(db_path).parent)
    asof=date.fromisoformat(today) if isinstance(today,str) else today or shanghai_clock().date()
    base=dict(start_date=START.isoformat(),asof=asof.isoformat(),rule_version=RULE_VERSION,week_ownership='monday',suppliers=[],source_date=None,monthly_reports=[])
    if asof<START:return project_score(dict(base,status='not_started',notice=f'本轮供应商积分自{START.isoformat()}起从100分重新起算。'),directory)
    folder=Path(db_path).parent
    try:batches,meta=read_local_facts(folder,asof=asof)
    except (sqlite3.Error,ValueError,OSError):batches,meta=[],dict(status='error')
    with sqlite3.connect(Path(db_path).resolve().as_uri()+'?mode=ro',uri=True) as c:
        c.execute('BEGIN')
        roster,aliases=catalogue(c);history=_manual(c);manual=active_manual(history);feedback=_feedback(c,roster,aliases)
        base['feedback_periods']=[dict(start=start,end=end,id=identity) for start,end,identity in c.execute(
            "SELECT start,end,id FROM feedback_versions f WHERE kind='period' AND revision="
            "(SELECT MAX(revision) FROM feedback_versions WHERE kind=f.kind AND start=f.start AND end=f.end) "
            "ORDER BY end,start") if end<=asof.isoformat()] if _has(c,'feedback_versions') else []
    # 全部计分均使用稳定编号作为内部标识，展示名称改动不影响余额。
    batches=[(m,d,[dict(r,supplier=str(r.get('supplier_no') or r.get('supplier') or '')) for r in rows]) for m,d,rows in batches if m in METRICS and START<=d<=asof]
    for m,d,rows in batches:
        for r in rows:
            no=r['supplier']
            if no and no not in roster:roster[no]=dict(supplier_no=no,supplier=r.get('supplier_name') or no,owner=r.get('owner') or '',aliases={no})
    for r in manual:
        no=r['supplier_no']
        roster.setdefault(no,dict(supplier_no=no,supplier=r['supplier_name'],owner=r.get('owner') or '',aliases={no}))
    names=set(roster)
    # 批次存在代表指标来源完整；仅此时为无活动主体补零事实。
    completed=[]
    for metric,day,rows in batches:
        proof=meta.get('batch_sources',{}).get(day.isoformat(),{}).get(metric,{})
        if not proof and day==asof:proof=meta.get('sources',{}).get(metric,{})
        if not proof and rows:proof=rows[0]
        zeros=[dict(supplier=no,supplier_no=no,skus=[],numerator=0,denominator=0,
                    business_date=proof.get('business_date'),source_result_id=proof.get('source_result_id') or proof.get('result_id'))
               for no in names if not any(r['supplier']==no for r in rows)]
        completed.append((metric,day,rows+zeros))
    batches=completed
    source_date=max((d.isoformat() for m,d,rs in batches),default=None)
    base['source_date']=source_date;items=[]
    # 公开来源只保留日期、状态、结果编号，路径和原始错误不进入公开接口。
    sources={}
    for metric in METRICS:
        raw=meta.get('sources',{}).get(metric,{})
        sources[metric]={k:(_safe(raw[k]) if raw[k] is not None else None) for k in ('status','business_date','expected_business_date','result_id','source_result_id') if k in raw}
    base['sources']=sources
    base['shipping_refresh']=meta.get('shipping_refresh',dict(version='',weeks={}))
    stored={(m,d):rs for m,d,rs in batches}
    ext=dict(feedback=[dict(r,supplier=r['supplier_no']) for r in feedback],manual=[dict(id=r['id'],supplier=r['supplier_no'],assessment_date=r['assessment_date'],points_delta=r['points_delta'],reason=r['reason']) for r in manual if r['kind']=='points'])
    for name in sorted(names):
        no=name;ref=roster[no]
        enriched,special=combine_external(batches,ext,name);projection=project_supplier(name,enriched,asof,manual=special)
        all_events=[e for year in range(START.year,asof.year+1) for e in project_supplier(name,enriched,asof,year=year,manual=special)['events']]
        daily=[]
        dates=[START+timedelta(days=i) for i in range((asof-START).days+1)]
        for day in dates:
            row=dict(date=day.isoformat(),metrics={})
            for metric in METRICS:
                records=[r for r in stored.get((metric,day),[]) if r.get('supplier')==name]
                n=_sum(r['numerator'] for r in records);den=_sum(r['denominator'] for r in records)
                value=float(n/den) if den else None
                row['metrics'][metric]=dict(numerator=str(n) if records else None,denominator=str(den) if records else None,rate=value,business_dates=_business_dates(records),status='current' if (metric,day) in stored else 'missing',source_result_ids=sorted({_safe(r['source_result_id']) for r in records if r.get('source_result_id')}))
                row[metric+'_rate']=value
            daily.append(row)
        fines=[];weeks=[]
        mondays=sorted({week_start(d) for m,d,rs in batches if m in METRICS and START<=d<=asof}|{date.fromisoformat(r['week_start']) for r in feedback if r['supplier_no']==no})
        for monday in mondays:
            end=monday+timedelta(days=6);first=max(monday,START)
            if end>asof:continue
            days=[first+timedelta(days=i) for i in range((end-first).days+1)]
            week=dict(start=first.isoformat(),week_start=monday.isoformat(),end=end.isoformat(),month=monday.strftime('%Y-%m'),metrics={})
            for metric in METRICS:
                records=[r for d in days for r in stored.get((metric,d),[]) if r.get('supplier')==name]
                complete=all((metric,d) in stored for d in days)
                n=_sum(r['numerator'] for r in records);den=_sum(r['denominator'] for r in records)
                week['metrics'][metric]=dict(rate=float(n/den) if complete and den else None,numerator=str(n) if complete else None,denominator=str(den) if complete else None,status='current' if complete else 'missing')
            fb=next((r for r in feedback if r['supplier_no']==no and r['week_start']==monday.isoformat()),None)
            week['feedback_score']=fb['score'] if fb else None
            # 三项违约金只取独立月重算。负反馈留周来源，金额在月结果中汇总。
            weeks.append(week)
        for r in manual:
            if r['supplier_no']==no and r['kind']=='fine':fines.append(dict(id=r['id'],day=r['assessment_date'],month=r['assessment_date'][:7],metric='manual',amount=r['fine_amount'],status='已录入',reason=_safe(r['reason']),period_start=r['assessment_date'],period_end=r['assessment_date'],rate=None,basis=None))
        events=[]
        for e in all_events:
            clean={k:v for k,v in e.items() if k not in ('components','supplier','source_key','reason')}
            clean['reason']=_safe(e['reason'])
            if e['kind']=='daily':
                records=[r for r in stored.get((e['metric'],date.fromisoformat(e['day'])),[]) if r.get('supplier')==no]
                clean.update(source_result_ids=sorted({_safe(r['source_result_id']) for r in records if r.get('source_result_id')}),business_dates=_business_dates(records),assessment_date=e['day'],sku_count=len({str(sku) for r in records for sku in r.get('skus',[])}))
            clean['components']=[{k:_safe(v) if k=='reason' else v for k,v in c.items() if k in ('metric','points_delta','numerator','denominator','rate','reason','feedback_score')} for c in e.get('components',[])]
            events.append(clean)
        visible_feedback=[dict(id=r['id'],start=r['start'],end=r['end'],score=r['score'],details=[{k:_safe(v) for k,v in d.items()} for d in r['details']]) for r in feedback if r['supplier_no']==no]
        items.append(dict(supplier_no=no,supplier=_safe(ref['supplier']),owner=_safe(ref.get('owner','')),current_score=projection['score'],events=events,daily=daily,weeks=weeks,fines=fines,feedback=visible_feedback,manual_history=[{k:_safe(v) if k in ('reason','supplier_name','owner') else v for k,v in r.items()} for r in history if (no and r['supplier_no']==no) or (not no and r['supplier_name']==name)]))
    from .score_monthly import public_results
    base['monthly_reports']=public_results(folder)
    return project_score(dict(base,status=meta.get('status','waiting'),notice=f'看板独立计分：全供应商自{START.isoformat()}从100分重新起算。日周月共用年度流水，前三项违约金独立月度重算。',suppliers=items,fine_basis='monthly_recompute'),directory)
