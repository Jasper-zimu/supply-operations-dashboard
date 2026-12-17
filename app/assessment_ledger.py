"""内部积分台账模型。网页仅可读取，不能提交任意加扣分或自行核准报告。"""
import json
from uuid import uuid4
from .storage import encode,now
from .assessment_rules import monthly_points,score_batch,VERSION
from .assessment_data import month_bounds,points_schedule
from .automation import shanghai_clock


def strings(value):
    if isinstance(value,dict):return {k:strings(v) for k,v in value.items()}
    from decimal import Decimal
    return str(value) if isinstance(value,Decimal) else value


class AssessmentLedger:
    def __init__(self,store,manual=None):
        from .manual_violations import ManualViolations
        self.store=store;self.manual=manual or ManualViolations(store,store.path.parent/'manual_violations')
        with store.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS assessment_reports(
                id TEXT PRIMARY KEY,month TEXT NOT NULL,status TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS assessment_ledger(
                id TEXT PRIMARY KEY,report_id TEXT NOT NULL UNIQUE REFERENCES assessment_reports(id),supplier_no TEXT NOT NULL,
                month TEXT NOT NULL,opening TEXT NOT NULL,closing TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(supplier_no,month));''')
            for table in ('assessment_reports','assessment_ledger'):
                for op in ('UPDATE','DELETE'):
                    c.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'考核与积分历史不可修改'); END")

    def entries(self,supplier_no=None):
        with self.store.connect() as c:
            rows=c.execute('SELECT * FROM assessment_ledger'+(' WHERE supplier_no=?' if supplier_no else '')+' ORDER BY month DESC,created_at DESC',
                           (supplier_no,) if supplier_no else ()).fetchall()
        return [{**dict(r),'payload':json.loads(r['payload'])} for r in rows]

    def summary(self,supplier_no):
        entries=self.entries(supplier_no)
        return dict(supplier_no=supplier_no,balance=entries[0]['closing'] if entries else None,
                    status='已结算' if entries else '待首次结算',entries=entries)

    def post_report(self,report_id):
        # 仅供未来正式报告核定链路内部调用；当前没有网页写入入口。
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            existing=c.execute('SELECT * FROM assessment_ledger WHERE report_id=?',(report_id,)).fetchone()
            if existing:return {**dict(existing),'payload':json.loads(existing['payload'])}
            row=c.execute('SELECT * FROM assessment_reports WHERE id=?',(report_id,)).fetchone()
            if not row or row['status']!='approved':raise ValueError('必须引用已核准正式月报')
            p=json.loads(row['payload']);month=row['month'];month_bounds(month)
            if month<'2026-10' or p.get('month')!=month:raise ValueError('报告月份不在积分生效范围或与内容不一致')
            if p.get('complete') is not True or p.get('verified') is not True or p.get('rule_version')!=VERSION:
                raise ValueError('正式月报未完整核验或规则版本不匹配')
            supplier=p.get('supplier_no')
            if not isinstance(supplier,str) or not supplier.strip():raise ValueError('正式报告缺少确定的供应商业务编号')
            counts=p.get('counts');weeks=p.get('weeks')
            if not isinstance(counts,dict) or set(counts)!={'shortage','timeliness','refund'} or not isinstance(weeks,list):
                raise ValueError('正式报告计数或周度核验结果不完整')
            schedule=points_schedule(month)
            if shanghai_clock().date().isoformat()<schedule['earliest_settlement_date']:
                raise ValueError('整月积分须等待所有归属周成熟后统一结算，最早'+schedule['earliest_settlement_date'])
            if p.get('week_starts')!=schedule['week_starts'] or len(weeks)!=len(schedule['week_starts']):
                raise ValueError('正式报告必须提供本月全部归属周，不能遗漏或重复周度积分依据')
            points=monthly_points(counts['shortage'],counts['timeliness'],counts['refund'],weeks)
            if points is None:raise ValueError('正式报告仍有待核查的积分依据')
            manual=self.manual.for_report(p.get('manual_review_id'),supplier)
            if manual['month']!=month:raise ValueError('人工违规核对月份与月报不一致')
            if month>'2026-10' and manual.get('redline_clear') is not True:raise ValueError('本月红线无违规尚未明确确认，不能自动按0结算积分')
            previous=c.execute('SELECT month,closing FROM assessment_ledger WHERE supplier_no=? ORDER BY month DESC LIMIT 1',(supplier,)).fetchone()
            if previous and previous['month']>=month:raise ValueError('已有同月或后续结算，须走显式更正流程，不能回插改写历史')
            opening=previous['closing'] if previous and previous['month'][:4]==month[:4] else '100'
            if p.get('redline') is not None:raise ValueError('红线考核尚未接入，看板不计算红线扣分或罚款')
            batch=score_batch(opening,points['additions'],points['deductions']+manual['points']);identity=uuid4().hex
            record=dict(id=identity,report_id=report_id,supplier_no=supplier,month=month,opening=str(batch['opening']),closing=str(batch['balance']),
                        payload=strings(dict(points=points,manual=manual,batch=batch,rule_version=VERSION)),created_at=now())
            c.execute('INSERT INTO assessment_ledger VALUES (?,?,?,?,?,?,?,?)',tuple(encode(record[k]) if k=='payload' else record[k] for k in ('id','report_id','supplier_no','month','opening','closing','payload','created_at')))
            return record
