"""已核定人工违规的不可变事实、年度候选及月度核对快照。核定不直接积分入账。"""
from collections import defaultdict
from datetime import date
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import json,re
from .storage import encode,now
from .automation import shanghai_clock
from .assessment_data import month_bounds

KINDS={'price':'违规涨价','shelf_life':'保质期违规'}
RULE='manual-20261030.1'

def digest(value):return sha256(encode(value).encode()).hexdigest()
def text(value,label):
    if not isinstance(value,str) or not value.strip() or len(value)>4000:raise ValueError(label+'须填写有效文本（最多4000字）')
    return value.strip()
def day(value):
    if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value):raise ValueError('日期须为YYYY-MM-DD')
    return date.fromisoformat(value)


class ManualViolations:
    def __init__(self,store,directory,today=None):
        self.store=store;self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True)
        self.clock=(lambda:date.fromisoformat(today)) if today else lambda:shanghai_clock().date()
        with store.connect() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS manual_violation_versions(id TEXT PRIMARY KEY,preview_id TEXT UNIQUE NOT NULL,
                case_key TEXT NOT NULL,revision INTEGER NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(case_key,revision))''')
            c.execute('''CREATE TABLE IF NOT EXISTS manual_violation_reviews(id TEXT PRIMARY KEY,month TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL)''')
            for table in ('manual_violation_versions','manual_violation_reviews'):
                for op in ('UPDATE','DELETE'):c.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'人工违规历史不可修改'); END")

    def _events(self,c):
        rows=c.execute('SELECT * FROM manual_violation_versions ORDER BY created_at DESC,rowid DESC').fetchall()
        return [{**{k:r[k] for k in ('id','preview_id','case_key','revision','created_at')},'data':json.loads(r['payload'])} for r in rows]

    def events(self):
        with self.store.connect() as c:return self._events(c)

    def _heads(self,events):
        heads={}
        for r in events:
            if r['case_key'] not in heads or r['revision']>heads[r['case_key']]['revision']:heads[r['case_key']]=r
        return list(heads.values())

    def _basis(self,events):return digest(sorted(r['id'] for r in self._heads(events)))

    def _calculate(self,events):
        active=[r for r in self._heads(events) if r['data']['status']=='confirmed'];counts=defaultdict(int);rows=[]
        for r in sorted(active,key=lambda r:(r['data']['confirmed_date'],r['data']['case_no'],r['case_key'])):
            d=r['data'];key=(d['supplier_no'],d['confirmed_date'][:4],d['kind']);counts[key]+=1;ordinal=counts[key]
            rows.append(dict(event_id=r['id'],revision=r['revision'],**d,ordinal=ordinal,points=10 if ordinal<3 else 20,fine=1000))
        return rows

    def _preview(self,data,events):
        identity=uuid4().hex;payload=dict(data=data,basis=self._basis(events))
        raw=encode(payload);(self.directory/(identity+'.json')).write_text(raw,encoding='utf-8')
        (self.directory/(identity+'.sha256')).write_text(sha256(raw.encode()).hexdigest(),encoding='ascii')
        key=digest([data['supplier_no'],data['kind'],data['case_no']]);temporary=dict(id='preview',case_key=key,revision=10**9,data=data)
        candidate=next((r for r in self._calculate(events+[temporary]) if r['event_id']=='preview'),None)
        return dict(preview_id=identity,data=data,candidate=candidate,notice='预览尚未保存。确认仅记录已核定事实，不直接改变年度积分或核定整月罚款。')

    def preview(self,body,supplier):
        allowed={'case_no','supplier_no','kind','occurred_date','confirmed_date','confirmed_by','evidence_ref','description','acknowledged','corrects','change_reason'}
        if not isinstance(body,dict) or set(body)-allowed:raise ValueError('违规参数无效，不接受客户端金额或扣分')
        if body.get('acknowledged') is not True:raise ValueError('请确认这是已核定违规事实')
        d={k:text(body.get(k),k) for k in ('case_no','supplier_no','kind','confirmed_by','evidence_ref','description')}
        if d['kind'] not in KINDS:raise ValueError('仅支持已确认的两类违规')
        a=day(body.get('occurred_date'));b=day(body.get('confirmed_date'))
        if a>b or b>self.clock() or b<date(2026,10,1):raise ValueError('发生日须不晚于核定日，核定日须在2026-10-01至今天之间')
        if not supplier or str(supplier.get('supplier_no'))!=d['supplier_no']:raise ValueError('供应商业务编号未获SRM核验')
        d.update(occurred_date=a.isoformat(),confirmed_date=b.isoformat(),month=b.strftime('%Y-%m'),status='confirmed',
                 supplier_name=str(supplier['supplier_name']),supplier_snapshot=json.loads(json.dumps(supplier,default=str)),rule_version=RULE)
        events=self.events();key=digest([d['supplier_no'],d['kind'],d['case_no']]);old=next((r for r in self._heads(events) if r['case_key']==key),None)
        if old:
            if body.get('corrects')!=old['id']:raise ValueError('事件编号已存在；更正须引用最新修订')
            d['corrects']=old['id'];d['change_reason']=text(body.get('change_reason'),'更正理由')
        elif body.get('corrects'):raise ValueError('更正编号与供应商、类型、事件编号不一致')
        return self._preview(d,events)

    def preview_void(self,identity,reason,reviewer,evidence):
        events=self.events();old=next((r for r in self._heads(events) if r['id']==identity),None)
        if not old or old['data']['status']!='confirmed':raise ValueError('只能撤销最新有效核定版本')
        d={**old['data'],'status':'void','corrects':identity,'change_reason':text(reason,'撤销理由'),
           'voided_by':text(reviewer,'撤销核定人'),'void_evidence':text(evidence,'撤销依据'),'voided_at':now()}
        return self._preview(d,events)

    def commit(self,preview_id):
        if not isinstance(preview_id,str) or not re.fullmatch('[0-9a-f]{32}',preview_id):raise ValueError('预览编号无效')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE');old=c.execute('SELECT id FROM manual_violation_versions WHERE preview_id=?',(preview_id,)).fetchone()
            if old:identity=old['id']
            else:
                path=self.directory/(preview_id+'.json');checksum=self.directory/(preview_id+'.sha256')
                if not path.is_file() or not checksum.is_file():raise ValueError('违规预览不存在')
                raw=path.read_text(encoding='utf-8')
                if sha256(raw.encode()).hexdigest()!=checksum.read_text(encoding='ascii'):raise ValueError('预览已变化，请重新核对')
                p=json.loads(raw);events=self._events(c)
                if p['basis']!=self._basis(events):raise ValueError('事件台账已变化，请重新预览以核对计次')
                d=p['data'];key=digest([d['supplier_no'],d['kind'],d['case_no']]);revision=c.execute('SELECT COALESCE(MAX(revision),0)+1 FROM manual_violation_versions WHERE case_key=?',(key,)).fetchone()[0]
                identity=uuid4().hex;c.execute('INSERT INTO manual_violation_versions VALUES (?,?,?,?,?,?)',(identity,preview_id,key,revision,encode(d),now()))
        return next(r for r in self.events() if r['id']==identity)

    def _snapshot(self,c,month):
        first,last,_=month_bounds(month)
        if month<'2026-10':raise ValueError('人工违规台账从2026-10起算')
        events=self._events(c);records=[r for r in self._calculate(events) if r['month']==month]
        # 前月修订会影响年度序号；后月新增不影响本月。
        affected={r['case_key'] for r in events if r['data']['confirmed_date'][:4]==month[:4] and r['data']['confirmed_date']<=last.isoformat()}
        dependencies=[r for r in self._heads(events) if r['case_key'] in affected]
        return dict(month=month,records=records,source_hash=digest(sorted(r['id'] for r in dependencies)),source_versions=sorted(r['id'] for r in dependencies),
                    points_candidate=sum(r['points'] for r in records),fine_candidate=sum(r['fine'] for r in records),rule_version=RULE)

    def summary(self,month):
        with self.store.connect() as c:
            c.execute('BEGIN');s=self._snapshot(c,month);r=c.execute('SELECT * FROM manual_violation_reviews WHERE month=? ORDER BY rowid DESC LIMIT 1',(month,)).fetchone()
            valid=bool(r and json.loads(r['payload'])['source_hash']==s['source_hash'])
            return dict(**s,complete=valid,review_id=r['id'] if valid else None,status='已核对' if valid else '待重新核对' if r else '待核对',
                        redline_clear=bool(valid and json.loads(r['payload']).get('redline_clear') is True),
                        fine=s['fine_candidate'] if valid else None,points=s['points_candidate'] if valid else None,
                        review_available=month_bounds(month)[1]<self.clock(),posted=False)

    def review(self,month,reviewer,evidence,*,redline_clear=False):
        if not isinstance(redline_clear,bool):raise ValueError('无红线确认须为明确布尔值')
        if month_bounds(month)[1]>=self.clock():raise ValueError('月份尚未结束，不能声明整月资料已完整核对')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE');s=self._snapshot(c,month);s.update(reviewer=text(reviewer,'复核人'),evidence_ref=text(evidence,'月度核对依据'),redline_clear=redline_clear)
            previous=c.execute('SELECT id,payload FROM manual_violation_reviews WHERE month=? ORDER BY rowid DESC LIMIT 1',(month,)).fetchone()
            if previous and json.loads(previous['payload'])==s:identity=previous['id']
            else:
                identity=uuid4().hex
                c.execute('INSERT INTO manual_violation_reviews VALUES (?,?,?,?)',(identity,month,encode(s),now()))
        return dict(id=identity,**s)

    def for_report(self,review_id,supplier_no):
        with self.store.connect() as c:
            c.execute('BEGIN');r=c.execute('SELECT * FROM manual_violation_reviews WHERE id=?',(review_id,)).fetchone()
            if not r:raise ValueError('人工违规月度核对版本不存在')
            saved=json.loads(r['payload']);current=self._snapshot(c,saved['month'])
            if saved['source_hash']!=current['source_hash']:raise ValueError('人工违规核对版本已过期，须重新核对')
            latest=c.execute('SELECT id FROM manual_violation_reviews WHERE month=? ORDER BY rowid DESC LIMIT 1',(saved['month'],)).fetchone()
            if saved['month']>'2026-10' and latest['id']!=review_id:raise ValueError('本月人工及红线核对版本已更新，须按最新确认重新生成并核准报告')
            rows=[v for v in saved['records'] if v['supplier_no']==supplier_no]
            return dict(month=saved['month'],review_id=review_id,points=sum(r['points'] for r in rows),fine=sum(r['fine'] for r in rows),records=rows,redline_clear=saved.get('redline_clear') is True)

    def export(self,month):
        import xlsxwriter
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE');s=self.summary(month);all_events=self._events(c);revisions=[r for r in all_events if r['data']['month']==month];heads={r['case_key']:r['id'] for r in self._heads(all_events)}
        path=self.directory/(uuid4().hex+'.xlsx');headers=[('supplier_no','供应商业务编号'),('supplier_name','供应商名称'),('case_no','核定事件编号'),('kind','类型'),('occurred_date','发生日'),('confirmed_date','核定日'),('ordinal','本年本类第几次'),('points','扣分候选'),('fine','违约金候选'),('confirmed_by','核定人'),('evidence_ref','核定依据'),('event_id','事件版本')]
        with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as w:
            sheet=w.add_worksheet('人工违规核定明细');sheet.write_row(0,0,[v for _,v in headers])
            for i,r in enumerate(s['records'],1):sheet.write_row(i,0,[KINDS.get(r[k],r[k]) if k=='kind' else r.get(k) for k,_ in headers])
            sheet.freeze_panes(1,0);sheet.set_column(0,len(headers)-1,24)
            history=w.add_worksheet('更正撤销历史');extra=[('status','核定状态'),('revision','修订'),('is_current','是否当前修订'),('current_version','当前版本'),('corrects','更正原版本'),('change_reason','更正撤销理由'),('voided_by','撤销核定人'),('void_evidence','撤销依据'),('description','事实说明')];history.write_row(0,0,[label for _,label in headers+extra])
            for i,r in enumerate(revisions,1):
                values={**r['data'],'event_id':r['id'],'revision':r['revision'],'is_current':'是' if heads[r['case_key']]==r['id'] else '否','current_version':heads[r['case_key']]}
                history.write_row(i,0,[values.get(k) for k,_ in headers+extra])
            history.freeze_panes(1,0);history.set_column(0,len(headers+extra)-1,24)
            sheet=w.add_worksheet('完整性及来源')
            for i,pair in enumerate([('核定月份',month),('状态',s['status']),('完整核对金额',s['fine'] if s['fine'] is not None else '待核对'),('完整核对扣分',s['points'] if s['points'] is not None else '待核对'),('核对版本',s['review_id']),('来源哈希',s['source_hash']),('规则',RULE),('说明','明细均为人工核定事实及候选；不代表已执行积分入账或核准月总罚款')]):sheet.write_row(i,0,pair)
            sheet.set_column(0,0,25);sheet.set_column(1,1,95)
        return path


def supplier_reference(number,config,folder):
    from .remote_sources import srm_credentials,srm_connection
    from psycopg2 import sql
    from psycopg2.extras import RealDictCursor
    pg=srm_credentials(config['workbench_root'])
    with srm_connection(pg,folder) as con,con.cursor(cursor_factory=RealDictCursor) as c:
        c.execute(sql.SQL('SELECT supplier_id,supplier_no,supplier_name,cooperation_status,deleted FROM {}.srm_supplier WHERE supplier_no=%s').format(sql.Identifier(pg.get('schema','srm'))),(text(number,'供应商业务编号'),));rows=c.fetchall()
    if len(rows)!=1:raise ValueError('SRM业务编号不存在或不唯一')
    return {**dict(rows[0]),'queried_at':now(),'notice':'主体参考快照；违规责任由所提供人工核定依据认定，不按当前合作状态自动推定'}
