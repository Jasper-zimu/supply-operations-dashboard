"""已确认的周期末合作名单与评分绑定；周奖罚仅为候选，不写结算账。"""
from collections import defaultdict
from datetime import datetime,timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import json
from .storage import encode,now
from .feedback import period_options
from .assessment_rules import week_changes,penalties,VERSION


def bind_period(version,history):
    if version['kind']!='period':raise ValueError('本接口仅绑定周期评分；月考核另按正式月度名单')
    options=period_options(version['start'],version['end'],'period');boundary=datetime.fromisoformat(options['end'])+timedelta(days=1)
    if options['start']<'2026-10-01':raise ValueError('本轮周期考核自2026-10-01生效，较早评分仅保留原始导入')
    if not isinstance(history,list) or not history:raise ValueError('SRM完整历史来源为空')
    groups=defaultdict(list);known=defaultdict(set);existed=set()
    for r in history:
        number=str(r.get('supplier_no') or '').strip();name=str(r.get('supplier_name') or '').strip()
        if not number or not name:raise ValueError('SRM历史缺少业务编号或名称')
        lo=datetime.fromisoformat(str(r['valid_from']));hi=datetime.fromisoformat(str(r['valid_to'])) if r.get('valid_to') else datetime.max
        if lo.tzinfo is not None or hi.tzinfo is not None:raise ValueError('SRM历史时区不符合已核验的北京时间无时区字段约定')
        if hi<lo:raise ValueError('SRM历史有效区间无效')
        if hi==lo:continue  # 半开区间长度为0，没有任何有效时刻，原快照仍完整留存。
        known[name].add(number)  # 评分文件可使用发布时的新名称；只认同一稳定业务编号，不借后期状态改期末名单。
        if lo<boundary:existed.add(number)
        if lo<boundary and hi>=boundary:groups[number].append(r)
    roster={}
    for number,states in groups.items():
        if len(states)!=1:raise ValueError('周期末SRM历史重叠，须核查：'+number)
        r=states[0]
        if r['cooperation_status']==2 and r['deleted']==0:roster[number]=r
    if not roster:raise ValueError('期末合作名单为空，不能发布空考核名单')
    claimed=defaultdict(list);outside=[]
    for raw in version['data']['scores']:
        ids=known.get(raw['code'],set())
        if not ids:raise ValueError('评分原代号未精确命中SRM历史，不能补默认分：'+raw['code'])
        if any(number in existed and number not in groups for number in ids):raise ValueError('评分主体缺少周期末历史覆盖，不能视为非合作：'+raw['code'])
        eligible=ids & set(roster)
        if len(eligible)>1:raise ValueError('评分代号对应多个期末合作主体：'+raw['code'])
        if eligible:claimed[next(iter(eligible))].append(raw)
        else:outside.append(dict(raw_code=raw['code'],score=raw['score'],reason='周期末非合作或已删除',historical_supplier_nos=sorted(ids)))
    records=[]
    for number,r in sorted(roster.items()):
        actual=claimed[number]
        if len(actual)>1:raise ValueError('同一合作主体存在多个原始评分，须核定：'+number)
        score=actual[0]['score'] if actual else '5'
        if not Decimal(score).is_finite() or not 0<=Decimal(score)<=5:raise ValueError('保存评分越界')
        weekly=options['usable_week']
        records.append(dict(supplier_no=number,supplier_name=r['supplier_name'],owner=r.get('responsible_person'),history_version=r['version'],
            score=score,source='实际导入' if actual else '本期已成功导入，期末合作名单内未提供评分，默认5分',raw_code=actual[0]['code'] if actual else None,
            week_points=str(week_changes(None,None,None,score)['feedback']) if weekly else None,
            proposed_fine=str(penalties(None,None,None,None,None,[score])['feedback']) if weekly else None))
    return dict(**options,feedback_version=version['id'],policy='period_end_active',cutoff=options['end']+'T23:59:59.999999+08:00',
                rule_version=VERSION,roster_count=len(records),actual_count=sum(r['raw_code'] is not None for r in records),
                default_count=sum(r['raw_code'] is None for r in records),outside_count=len(outside),records=records,outside_scores=outside,
                posted=False,notice='周期末合作名单已锁定；周奖罚为待核定候选，不是月罚款合计或年度积分余额。一般周期不生成周奖罚。')


class BindingStore:
    def __init__(self,store,feedback,directory):
        self.store=store;self.feedback=feedback;self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True)
        with store.connect() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS feedback_bindings(id TEXT PRIMARY KEY,feedback_version TEXT NOT NULL REFERENCES feedback_versions(id),
                revision INTEGER NOT NULL,history_hash TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(feedback_version,revision),UNIQUE(feedback_version,history_hash))''')
            for op in ('UPDATE','DELETE'):c.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_feedback_bindings_{op} BEFORE {op} ON feedback_bindings BEGIN SELECT RAISE(ABORT,'周期考核绑定不可修改'); END")

    def save(self,version_id,history):
        history=json.loads(json.dumps(history,ensure_ascii=False,default=str));canonical=encode(sorted(history,key=encode));digest=sha256(canonical.encode()).hexdigest()
        data=bind_period(self.feedback.get(version_id),history);data['history_hash']=digest
        source=self.directory/(digest+'.json')
        if source.exists() and source.read_text(encoding='utf-8')!=canonical:raise ValueError('SRM锁定来源已变化')
        if not source.exists():source.write_text(canonical,encoding='utf-8')
        data['history_source']=str(source.resolve())
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE');old=c.execute('SELECT id FROM feedback_bindings WHERE feedback_version=? AND history_hash=?',(version_id,digest)).fetchone()
            if old:identity=old['id']
            else:
                identity=sha256((version_id+'|'+digest).encode()).hexdigest()
                revision=c.execute('SELECT COALESCE(MAX(revision),0)+1 FROM feedback_bindings WHERE feedback_version=?',(version_id,)).fetchone()[0]
                c.execute('INSERT INTO feedback_bindings VALUES (?,?,?,?,?,?)',(identity,version_id,revision,digest,encode(data),now()))
        return self.get(identity)

    def get(self,identity):
        with self.store.connect() as c:r=c.execute('SELECT * FROM feedback_bindings WHERE id=?',(identity,)).fetchone()
        if not r:raise ValueError('周期考核绑定版本不存在')
        value=dict(r);value['data']=json.loads(value.pop('payload'));return value

    def latest(self,version_id):
        with self.store.connect() as c:r=c.execute('SELECT id FROM feedback_bindings WHERE feedback_version=? ORDER BY revision DESC LIMIT 1',(version_id,)).fetchone()
        return self.get(r['id']) if r else None

    def acquire(self,version_id,config):
        from .remote_sources import srm_credentials,srm_connection
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor
        v=self.feedback.get(version_id);options=period_options(v['start'],v['end'],v['kind'])
        if options['kind']!='period':raise ValueError('仅支持周期末名单绑定')
        boundary=(datetime.fromisoformat(v['end'])+timedelta(days=1)).isoformat()
        pg=srm_credentials(config['workbench_root'])
        with srm_connection(pg,self.directory/'connection') as con,con.cursor(cursor_factory=RealDictCursor) as c:
            c.execute(sql.SQL('SELECT supplier_id,supplier_no,supplier_name,cooperation_status,deleted,responsible_person,version,valid_from,valid_to FROM {}.srm_supplier_history').format(sql.Identifier(pg.get('schema','srm'))))
            history=[dict(r) for r in c.fetchall()]
        return self.save(version_id,history)

    def export(self,identity):
        import xlsxwriter
        from uuid import uuid4
        v=self.get(identity);d=v['data'];path=self.directory/(uuid4().hex+'.xlsx')
        with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as w:
            fields=[('supplier_no','供应商业务编号'),('supplier_name','供应商名称'),('score','最终分'),('source','分数来源'),('raw_code','原评分代号'),('week_points','周积分候选'),('proposed_fine','周违约金候选'),('history_version','SRM历史版本')]
            s=w.add_worksheet('期末考核名单');s.write_row(0,0,[label for _,label in fields])
            for i,r in enumerate(d['records'],1):s.write_row(i,0,[r.get(k) for k,_ in fields])
            s.freeze_panes(1,0);s.autofilter(0,0,len(d['records']),len(fields)-1);s.set_column(0,len(fields)-1,25)
            s=w.add_worksheet('范围外原评分');s.write_row(0,0,['原代号','原分','原因','历史编号'])
            for i,r in enumerate(d['outside_scores'],1):s.write_row(i,0,[r['raw_code'],r['score'],r['reason'],','.join(r['historical_supplier_nos'])])
            s.set_column(0,3,30);s=w.add_worksheet('来源与版本')
            for i,pair in enumerate([('绑定版本',identity),('原评分版本',d['feedback_version']),('周期',d['start']+'至'+d['end']),('名单规则',d['policy']),('SRM来源SHA256',d['history_hash']),('规则版本',d['rule_version']),('说明',d['notice'])]):s.write_row(i,0,pair)
            s.set_column(0,0,25);s.set_column(1,1,90)
        return path
