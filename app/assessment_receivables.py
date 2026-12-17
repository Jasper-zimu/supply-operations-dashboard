"""应缴、收款、核销不可变台账；只引用已核准报告，不接受页面自报罚款。"""
from datetime import date,timedelta
from decimal import Decimal
from hashlib import sha256
import json
from uuid import uuid4

from .assessment_data import month_bounds,points_schedule
from .assessment_rules import VERSION,penalties,combined_fines,number,money
from .assessment_ledger import strings
from .automation import shanghai_clock
from .manual_violations import text
from .storage import encode,now

class Receivables:
    def __init__(self,store,manual,*,today=None):
        self.store=store;self.manual=manual;self.today=today
        with store.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS assessment_receivables(
                id TEXT PRIMARY KEY,report_id TEXT NOT NULL UNIQUE REFERENCES assessment_reports(id),
                month TEXT NOT NULL,supplier_no TEXT NOT NULL,amount TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(supplier_no,month));
                CREATE TABLE IF NOT EXISTS assessment_payments(
                id TEXT PRIMARY KEY,receivable_id TEXT NOT NULL REFERENCES assessment_receivables(id),
                receipt_no TEXT NOT NULL UNIQUE,paid_date TEXT NOT NULL,amount TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS assessment_reconciliations(
                id TEXT PRIMARY KEY,payment_id TEXT NOT NULL UNIQUE REFERENCES assessment_payments(id),
                payload TEXT NOT NULL,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS assessment_receivable_adjustments(
                id TEXT PRIMARY KEY,receivable_id TEXT NOT NULL REFERENCES assessment_receivables(id),
                report_id TEXT NOT NULL UNIQUE REFERENCES assessment_reports(id),previous_report_id TEXT NOT NULL,
                delta TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(receivable_id,previous_report_id));''')
            for table in ('assessment_receivables','assessment_payments','assessment_reconciliations','assessment_receivable_adjustments'):
                for op in ('UPDATE','DELETE'):
                    c.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'应缴缴纳核销历史不可修改'); END")

    def _day(self,value):
        try:chosen=date.fromisoformat(value)
        except (TypeError,ValueError):raise ValueError('日期须为YYYY-MM-DD')
        current=date.fromisoformat(self.today) if self.today else shanghai_clock().date()
        if chosen>current:raise ValueError('不能录入未来日期')
        return chosen

    @staticmethod
    def _record(row):
        return {**dict(row),'payload':json.loads(row['payload'])}

    def list(self,month,supplier_no=None):
        month_bounds(month)
        with self.store.connect() as c:
            rows=c.execute('SELECT * FROM assessment_receivables WHERE month=?'+(' AND supplier_no=?' if supplier_no else '')+' ORDER BY supplier_no',(month,supplier_no) if supplier_no else (month,)).fetchall()
        return [self._record(r) for r in rows]

    def _validated(self,c,report_id):
        report_id=text(report_id,'正式报告编号')
        report=c.execute('SELECT * FROM assessment_reports WHERE id=?',(report_id,)).fetchone()
        if not report or report['status']!='approved':raise ValueError('应缴必须引用已核准正式报告')
        p=json.loads(report['payload']);month=report['month'];first,last,_=month_bounds(month)
        if month<'2026-10' or p.get('month')!=month:raise ValueError('报告月份不一致或未生效')
        if self._day(last.isoformat())<last:raise ValueError('月份尚未结束')
        if p.get('verified') is not True or p.get('financial_complete') is not True or p.get('rule_version')!=VERSION:
            raise ValueError('全部罚项须齐备、核验并核准后统一确认应缴')
        supplier=text(p.get('supplier_no'),'供应商业务编号')
        if not p.get('source_versions'):raise ValueError('正式报告缺少来源版本')
        basis=p.get('fine_basis')
        required={'shortage_rate','monthly_net','timely_rate','untimely_net','merchant_refund','feedback_week_scores','rate_evidence','refund_complete','feedback_complete','feedback_week_starts'}
        if not isinstance(basis,dict) or not required<=set(basis):raise ValueError('四项罚款依据未齐备')
        if basis['refund_complete'] is not True or basis['feedback_complete'] is not True:raise ValueError('商责或负反馈来源未完整核验')
        starts=points_schedule(month)['week_starts'];scores=basis['feedback_week_scores']
        scopes=basis.get('feedback_week_scope',[True]*len(starts))
        if basis['feedback_week_starts']!=starts or not isinstance(scores,list) or not isinstance(scopes,list) or len(scopes)!=len(starts) or any(type(v) is not bool for v in scopes) or len(scores)!=sum(scopes):raise ValueError('负反馈必须覆盖本月全部归属周及考核范围，不得遗漏或重复')
        if 'feedback_week_scope' in basis:
            refs=basis.get('feedback_weeks')
            if not isinstance(refs,list) or len(refs)!=len(starts):raise ValueError('各周考核范围须有不可变期末绑定依据')
            expected=[]
            for start,in_scope,ref in zip(starts,scopes,refs):
                if not isinstance(ref,dict) or ref.get('start')!=start or ref.get('in_scope') is not in_scope:raise ValueError('周考核范围与依据不一致')
                binding=c.execute('SELECT * FROM feedback_bindings WHERE id=?',(ref.get('binding_id'),)).fetchone()
                if not binding:raise ValueError('周考核绑定依据不存在')
                data=json.loads(binding['payload']);end=(date.fromisoformat(start)+timedelta(days=6)).isoformat()
                if data.get('start')!=start or data.get('end')!=end or ref.get('feedback_version')!=binding['feedback_version']:raise ValueError('周绑定的周期或评分版本不一致')
                records=[v for v in data['records'] if v['supplier_no']==supplier]
                if len(records)>1 or bool(records)!=in_scope:raise ValueError('供应商是否纳入本周考核与期末名单不一致')
                if records:expected.append(number(records[0]['score']))
            if [number(v) for v in scores]!=expected:raise ValueError('周评分与不可变绑定依据不一致')
        proof=basis['rate_evidence']
        if not isinstance(proof,dict) or set(proof)!={'shortage','timeliness'}:raise ValueError('缺品准时须有完整成熟业务依据')
        for evidence in proof.values():
            if not isinstance(evidence,dict) or evidence.get('complete') is not True or evidence.get('mature') is not True or evidence.get('numerator') is None or evidence.get('denominator') is None:
                raise ValueError('缺品准时业务依据须逐项完整、成熟且分子分母齐备，不能只引用裸比例')
        core=penalties(*(basis[k] for k in ('shortage_rate','monthly_net','timely_rate','untimely_net','merchant_refund','feedback_week_scores')),rate_evidence=proof)
        manual=self.manual.for_report(p.get('manual_review_id'),supplier)
        if manual['month']!=month:raise ValueError('人工违规核对月份不一致')
        total=combined_fines(core,manual['fine'])['total']
        if total is None:raise ValueError('仍有待核定罚项，不能确认部分应缴')
        return report,p,month,supplier,core,manual,total

    def preview(self,report_id):
        with self.store.connect() as c:
            c.execute('BEGIN')
            report,p,month,supplier,core,manual,total=self._validated(c,report_id)
        return strings(dict(report_id=report_id,month=month,supplier_no=supplier,supplier_name=p.get('supplier_name'),amount=str(money(total)),core=core,manual=manual,rule_version=VERSION))

    def confirm(self,report_id,reviewer,evidence):
        report_id=text(report_id,'正式报告编号')
        reviewer=text(reviewer,'应缴确认人');evidence=text(evidence,'应缴核定依据')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM assessment_receivables WHERE report_id=?',(report_id,)).fetchone()
            if old:return self._record(old)
            report,p,month,supplier,core,manual,total=self._validated(c,report_id)
            if c.execute('SELECT 1 FROM assessment_receivables WHERE supplier_no=? AND month=?',(supplier,month)).fetchone():raise ValueError('同供应商本月已有应缴，不能覆盖；须另行核对更正')
            identity=uuid4().hex;payload=strings(dict(core=core,manual=manual,report_sha256=sha256(report['payload'].encode()).hexdigest(),
                reviewer=reviewer,evidence=evidence,rule_version=VERSION,supplier_name=p.get('supplier_name'),scope='全部罚项齐备后统一应缴，独立于积分成熟时点'))
            values=(identity,report_id,month,supplier,str(money(total)),encode(payload),now())
            c.execute('INSERT INTO assessment_receivables VALUES (?,?,?,?,?,?,?)',values)
            return self._record(c.execute('SELECT * FROM assessment_receivables WHERE id=?',(identity,)).fetchone())

    def _current(self,c,receivable_id):
        due=c.execute('SELECT * FROM assessment_receivables WHERE id=?',(receivable_id,)).fetchone()
        if not due:raise ValueError('应缴记录不存在')
        adjustments=[self._record(r) for r in c.execute('SELECT * FROM assessment_receivable_adjustments WHERE receivable_id=? ORDER BY rowid',(receivable_id,))]
        amount=Decimal(due['amount'])+sum((Decimal(r['delta']) for r in adjustments),Decimal(0))
        return due,adjustments,money(amount),adjustments[-1]['report_id'] if adjustments else due['report_id']

    def _adjustment(self,c,receivable_id,report_id):
        receivable_id=text(receivable_id,'应缴编号');report_id=text(report_id,'更正报告编号')
        due,adjustments,current,head=self._current(c,receivable_id)
        report,p,month,supplier,core,manual,total=self._validated(c,report_id)
        if due['month']!=month or due['supplier_no']!=supplier:raise ValueError('更正报告必须属于同一供应商和考核月份')
        if report_id==head or p.get('corrects')!=head:raise ValueError('更正报告未衔接当前应缴报告版本，请重新核对')
        return strings(dict(receivable_id=receivable_id,report_id=report_id,previous_report_id=head,
            month=month,supplier_no=supplier,supplier_name=p.get('supplier_name'),previous_amount=str(current),amount=str(money(total)),delta=str(money(total-current)),
            core=core,manual=manual,rule_version=VERSION,report_sha256=sha256(report['payload'].encode()).hexdigest()))

    def preview_adjustment(self,receivable_id,report_id):
        with self.store.connect() as c:
            c.execute('BEGIN');return self._adjustment(c,receivable_id,report_id)

    def adjust(self,receivable_id,report_id,previous_report_id,reviewer,evidence,reason):
        receivable_id=text(receivable_id,'应缴编号');report_id=text(report_id,'更正报告编号');previous_report_id=text(previous_report_id,'原报告版本')
        reviewer=text(reviewer,'更正确认人');evidence=text(evidence,'更正核准依据');reason=text(reason,'更正理由')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM assessment_receivable_adjustments WHERE report_id=?',(report_id,)).fetchone()
            if old:
                if old['receivable_id']!=receivable_id or old['previous_report_id']!=previous_report_id:raise ValueError('更正报告已用于其他应缴版本')
                return self._record(old)
            p=self._adjustment(c,receivable_id,report_id)
            if p['previous_report_id']!=previous_report_id:raise ValueError('应缴版本已变化，请重新预览更正差额')
            p.update(reviewer=reviewer,evidence=evidence,reason=reason,notice='保留原账，追加差额；多缴由人工处理，不自动退款')
            identity=uuid4().hex
            c.execute('INSERT INTO assessment_receivable_adjustments VALUES (?,?,?,?,?,?,?)',(identity,receivable_id,report_id,previous_report_id,p['delta'],encode(p),now()))
            return self._record(c.execute('SELECT * FROM assessment_receivable_adjustments WHERE id=?',(identity,)).fetchone())

    def receive(self,receivable_id,receipt_no,paid_date,amount,registered_by,evidence):
        receivable_id=text(receivable_id,'应缴编号')
        receipt_no=text(receipt_no,'唯一收款凭据流水');registered_by=text(registered_by,'登记人');evidence=text(evidence,'收款依据')
        chosen=self._day(paid_date);value=number(amount)
        if value<=0 or value!=money(value):raise ValueError('缴纳金额须大于0且精确到分')
        body=dict(receivable_id=receivable_id,receipt_no=receipt_no,paid_date=chosen.isoformat(),amount=str(money(value)),registered_by=registered_by,evidence=evidence)
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM assessment_payments WHERE receipt_no=?',(receipt_no,)).fetchone()
            if old:
                if json.loads(old['payload'])!=body:raise ValueError('凭据流水已存在且内容不同，不能重复或改写')
                return self._record(old)
            due,adjustments,current,head=self._current(c,receivable_id)
            paid=sum((Decimal(r[0]) for r in c.execute('SELECT amount FROM assessment_payments WHERE receivable_id=?',(receivable_id,))),Decimal(0))
            if paid+value>current:raise ValueError('累计缴纳超过当前已确认应缴，请核对凭据；多缴部分待人工处理')
            identity=uuid4().hex
            c.execute('INSERT INTO assessment_payments VALUES (?,?,?,?,?,?,?)',(identity,receivable_id,receipt_no,chosen.isoformat(),body['amount'],encode(body),now()))
            return self._record(c.execute('SELECT * FROM assessment_payments WHERE id=?',(identity,)).fetchone())

    def reconcile(self,payment_id,reconciled_date,reviewer,evidence):
        payment_id=text(payment_id,'付款编号')
        chosen=self._day(reconciled_date);reviewer=text(reviewer,'核销人');evidence=text(evidence,'核销依据')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM assessment_reconciliations WHERE payment_id=?',(payment_id,)).fetchone()
            if old:return self._record(old)
            payment=c.execute('SELECT * FROM assessment_payments WHERE id=?',(payment_id,)).fetchone()
            if not payment:raise ValueError('须引用已登记付款，不能直接核销应缴')
            if chosen<date.fromisoformat(payment['paid_date']):raise ValueError('核销日期不能早于缴纳日期')
            _,_,current,_=self._current(c,payment['receivable_id'])
            settled=sum((Decimal(json.loads(r[0])['amount']) for r in c.execute('SELECT r.payload FROM assessment_reconciliations r JOIN assessment_payments p ON p.id=r.payment_id WHERE p.receivable_id=?',(payment['receivable_id'],))),Decimal(0))
            if settled+Decimal(payment['amount'])>current:raise ValueError('本笔核销将超过更正后应缴，多缴部分须人工处理；既有核销历史保持不变')
            identity=uuid4().hex;payload=dict(reconciled_date=chosen.isoformat(),reviewer=reviewer,evidence=evidence,amount=payment['amount'])
            c.execute('INSERT INTO assessment_reconciliations VALUES (?,?,?,?)',(identity,payment_id,encode(payload),now()))
            return self._record(c.execute('SELECT * FROM assessment_reconciliations WHERE id=?',(identity,)).fetchone())

    def summary(self,identity):
        with self.store.connect() as c:
            c.execute('BEGIN');return self._summary(c,identity)

    def _summary(self,c,identity):
        due,adjustments,amount,head=self._current(c,identity)
        payments=[self._record(r) for r in c.execute('SELECT * FROM assessment_payments WHERE receivable_id=? ORDER BY paid_date,created_at,rowid',(identity,))]
        reconciliations=[self._record(r) for r in c.execute('SELECT r.* FROM assessment_reconciliations r JOIN assessment_payments p ON p.id=r.payment_id WHERE p.receivable_id=? ORDER BY r.created_at,r.rowid',(identity,))]
        paid=sum((Decimal(r['amount']) for r in payments),Decimal(0));settled=sum((Decimal(r['payload']['amount']) for r in reconciliations),Decimal(0))
        closed={r['payment_id'] for r in reconciliations}
        for payment in payments:payment['can_reconcile']=payment['id'] not in closed and settled+Decimal(payment['amount'])<=amount
        overpaid=max(Decimal(0),paid-amount);unpaid=max(Decimal(0),amount-paid)
        status='多缴待人工处理' if overpaid else '无应缴' if amount==0 else '已核销' if settled==amount else '已缴清待核销' if paid==amount else '部分缴纳' if paid else '待缴纳'
        return dict(receivable=self._record(due),original_amount=due['amount'],current_amount=str(amount),current_report_id=head,
            adjustment_amount=str(money(amount-Decimal(due['amount']))),adjustments=adjustments,overpaid=str(money(overpaid)),
            paid=str(money(paid)),unpaid=str(money(unpaid)),reconciled=str(money(settled)),unreconciled=str(money(paid-settled)),status=status,payments=payments,reconciliations=reconciliations)

    def export(self,month,path,*,supplier_no=None):
        import xlsxwriter
        month_bounds(month)
        with self.store.connect() as c:
            c.execute('BEGIN')
            ids=c.execute('SELECT id FROM assessment_receivables WHERE month=?'+(' AND supplier_no=?' if supplier_no else '')+' ORDER BY supplier_no',(month,supplier_no) if supplier_no else (month,)).fetchall()
            records=[self._summary(c,r['id']) for r in ids]
        with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as wb:
            sheets={}
            for title,headers in [('应缴汇总',['供应商编号','供应商名称','月份','当前应缴','已缴','未缴','已核销','待核销','状态','初始报告','应缴编号','原应缴','累计差额','多缴待人工处理','当前报告']),('缴纳流水',['供应商编号','应缴编号','凭据流水','日期','金额','登记人','依据','付款编号']),('核销明细',['供应商编号','付款编号','日期','金额','核销人','依据','核销编号']),('核定依据',['供应商编号','应缴编号','缺品罚款','准时罚款','商责罚款','负反馈罚款','人工违规罚款','确认人','依据','规则版本','报告SHA256']),('应缴调整历史',['供应商编号','应缴编号','前报告','更正报告','前应缴','差额','更正后应缴','确认人','依据','更正理由','更正报告SHA256','调整编号','缺品罚款','准时罚款','商责罚款','负反馈罚款','人工罚款','人工核对版本'])]:
                ws=wb.add_worksheet(title);ws.write_row(0,0,headers);ws.freeze_panes(1,0);ws.set_column(0,len(headers)-1,24);sheets[title]=[ws,1]
            def add(title,row):
                ws,index=sheets[title];ws.write_row(index,0,row);sheets[title][1]+=1
            for r in records:
                a=r['receivable'];p=a['payload'];no=a['supplier_no']
                add('应缴汇总',[no,p.get('supplier_name'),month,r['current_amount'],r['paid'],r['unpaid'],r['reconciled'],r['unreconciled'],r['status'],a['report_id'],a['id'],a['amount'],r['adjustment_amount'],r['overpaid'],r['current_report_id']])
                for v in r['adjustments']:
                    d=v['payload'];add('应缴调整历史',[no,a['id'],v['previous_report_id'],v['report_id'],d['previous_amount'],v['delta'],d['amount'],d['reviewer'],d['evidence'],d['reason'],d['report_sha256'],v['id'],*[d['core'][k] for k in ('shortage','timeliness','refund','feedback')],d['manual']['fine'],d['manual']['review_id']])
                for v in r['payments']:add('缴纳流水',[no,a['id'],v['receipt_no'],v['paid_date'],v['amount'],v['payload']['registered_by'],v['payload']['evidence'],v['id']])
                for v in r['reconciliations']:add('核销明细',[no,v['payment_id'],v['payload']['reconciled_date'],v['payload']['amount'],v['payload']['reviewer'],v['payload']['evidence'],v['id']])
                add('核定依据',[no,a['id'],*[p['core'][k] for k in ('shortage','timeliness','refund','feedback')],p['manual']['fine'],p['reviewer'],p['evidence'],p['rule_version'],p['report_sha256']])
        return path
