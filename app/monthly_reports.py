"""可信内部月计算结果汇合、不可变候选及显式业务核准；不执行积分或收款。"""
from datetime import date,timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from .assessment_data import month_bounds,points_schedule
from .assessment_rules import VERSION as RULE_VERSION,number,penalties,combined_fines
from .assessment_ledger import strings
from .monthly_orders import _cohort,VERSION as ORDER_VERSION
from .monthly_shortage import VERSION as SHORTAGE_VERSION
from .manual_violations import text
from .automation import shanghai_clock
from .storage import encode,now

VERSION='monthly-reports-20261112.1'
REPORT_SCOPE="status='approved' AND json_extract(payload,'$.month_candidate') IN (SELECT candidate_id FROM assessment_month_approvals)"
def digest(value):return sha256(encode(value).encode()).hexdigest()

def rate_metric(n,d,complete):
    if complete is not True or n is None or d is None:return dict(numerator=None,denominator=None,rate=None,complete=False,mature=False,status='待来源')
    n,d=number(n),number(d);valid=not (n and not d) and n<=d
    return dict(numerator=str(n),denominator=str(d),rate=float(n/d) if d and valid else None,complete=valid,mature=True,status='已齐备' if d and valid else '无有效业务，免考' if valid else '分子分母异常待核查')

class MonthlyReports:
    def __init__(self,store,feedback,bindings,manual,directory,*,today=None):
        self.store=store;self.feedback=feedback;self.bindings=bindings;self.manual=manual;self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True);self.today=today
        with store.connect() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS assessment_month_candidates(
                id TEXT PRIMARY KEY,month TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS assessment_month_approvals(
                id TEXT PRIMARY KEY,candidate_id TEXT NOT NULL UNIQUE REFERENCES assessment_month_candidates(id),payload TEXT NOT NULL,created_at TEXT NOT NULL);''')
            for table in ('assessment_month_candidates','assessment_month_approvals'):
                for op in ('UPDATE','DELETE'):c.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'月候选与核准历史不可修改'); END")

    def _external(self,month,snapshot):
        first,last,_=month_bounds(month);monthly=self.feedback.latest('month',first.isoformat(),last.isoformat());weeks=[]
        if snapshot.get('purpose')=='review':
            from .monthly_feedback import review_weeks
            weeks=review_weeks(self.feedback,month,snapshot)
        else:
            for start in points_schedule(month)['week_starts']:
                end=(date.fromisoformat(start)+timedelta(days=6)).isoformat();v=self.feedback.latest('period',start,end)
                bound=self.bindings.latest(v['id']) if v else None
                weeks.append(dict(start=start,feedback=v['id'] if v else None,binding=bound))
        manual=self.manual.summary(month)
        if snapshot.get('purpose')=='review' and month=='2026-10' and not manual['complete']:
            manual={**manual,'complete':True,'review_id':None,'assumed_no_events':True,
                'source_hash':digest([manual['source_hash'],'用户本次确认十月人工及红线无违规；仅用于复核']),
                'notice':'仅本次十月按用户确认假设无人工及红线违规，不伪造人工核定记录。'}
        return dict(monthly=monthly,weeks=weeks,manual=manual)

    @staticmethod
    def _assert_cohort(c,month,checksum):
        rows=c.execute('SELECT m.payload FROM assessment_month_candidates m JOIN assessment_month_approvals a ON a.candidate_id=m.id WHERE m.month=?',(month,)).fetchall()
        if any(json.loads(r['payload'])['cohort']['sha256']!=checksum for r in rows):raise ValueError('本月七日名单已随正式报告冻结，不能切换另一名单混合核准；须另行核对名单更正')

    @staticmethod
    def _external_key(external):
        return dict(monthly=external['monthly']['id'] if external['monthly'] else None,
            weeks=[dict(start=w['start'],feedback=w['feedback'],binding=w['binding']['id'] if w['binding'] else None) for w in external['weeks']],
            manual_review=external['manual']['review_id'],manual_source=external['manual']['source_hash'])

    def _month_scores(self,snapshot,cohort,version):
        if not version:return {no:dict(score=None,status='待整月评分导入') for no in cohort}
        aliases=dict(snapshot.get('score_aliases',{}));conflicts=snapshot.get('score_alias_conflicts',{})
        for no,member in cohort.items():
            name=member.get('supplier_name')
            if name in conflicts:continue
            if name in aliases and aliases[name]!=no:raise ValueError('整月评分代号对应多个主体')
            aliases[name]=no
        claimed={};unknown=[]
        for raw in version['data']['scores']:
            if raw['code'] in conflicts or raw['code'] not in aliases:unknown.append(raw['code']);continue
            no=aliases[raw['code']]
            if no not in cohort:continue
            if no in claimed:raise ValueError('整月评分多个原代号映射同一主体，须核对最终分')
            score=number(raw['score'])
            if score>5:raise ValueError('整月评分超出0—5分')
            claimed[no]=str(score)
        if unknown:return {no:dict(score=None,status='整月评分存在未匹配代号，待核查',unknown_codes=unknown,version=version['id']) for no in cohort}
        return {no:dict(score=claimed.get(no,'5'),status='实际整月分' if no in claimed else '整月完整导入、名单内未提供，默认5分',version=version['id']) for no in cohort}

    def prepare(self,month,cohort_path,*,shortage=None,orders=None):
        """仅供内部计算链调用；网页没有提交任意结果对象的接口。"""
        current=date.fromisoformat(self.today) if self.today else shanghai_clock().date()
        snapshot,cohort,cohort_proof=_cohort(cohort_path,month,current)
        inputs=json.loads(encode(dict(shortage=shortage,orders=orders)))
        for kind,expected in (('shortage',SHORTAGE_VERSION),('orders',ORDER_VERSION)):
            result=inputs[kind]
            if result is not None and (result.get('month')!=month or result.get('version')!=expected or result.get('cohort',{}).get('sha256')!=cohort_proof['sha256']):raise ValueError('月来源月份、引擎版本或冻结名单不一致')
        external=self._external(month,snapshot);external_key=self._external_key(external)
        semantic=dict(month=month,version=VERSION,rule_version=RULE_VERSION,cohort=cohort_proof,inputs=inputs,external=external_key)
        semantic_hash=digest(semantic);heads={}
        for report in self.reports(month):heads.setdefault(report['payload']['supplier_no'],report['id'])
        heads={no:heads.get(no) for no in cohort}
        with self.store.connect() as c:
            if snapshot.get('purpose')!='review':self._assert_cohort(c,month,cohort_proof['sha256'])
            previous=c.execute("SELECT m.id FROM assessment_month_candidates m JOIN assessment_month_approvals a ON a.candidate_id=m.id WHERE m.month=? AND json_extract(m.payload,'$.semantic_hash')=? ORDER BY m.rowid DESC",(month,semantic_hash)).fetchall()
            for approved in previous:
                if all(heads[no]==digest([approved['id'],no]) for no in cohort):return self.get(approved['id'])
            identity=digest(dict(semantic=semantic_hash,heads=heads))
            if c.execute('SELECT 1 FROM assessment_month_candidates WHERE id=?',(identity,)).fetchone():return self.get(identity)
        shortage=inputs['shortage'] or {};orders=inputs['orders'] or {}
        def index(source):
            rows={}
            for r in source.get('supplier_rows',[]):
                if r.get('p0'):continue
                no=r['supplier_no']
                if no not in cohort or no in rows:raise ValueError('月来源主体不在冻结名单或重复')
                rows[no]=r
            return rows
        short_rows=index(shortage);order_rows=index(orders);month_scores=self._month_scores(snapshot,cohort,external['monthly'])
        source_versions=[cohort_proof['sha256'],*[digest(v) for v in inputs.values() if v is not None],digest(external_key)]
        rows=[]
        for no,member in sorted(cohort.items()):
            s=short_rows.get(no,{});o=order_rows.get(no,{})
            metrics={'shortage':rate_metric(s.get('merchant_numerator'),s.get('denominator'),shortage.get('complete') is True)}
            for metric in ('timeliness','refund'):
                value=o.get(metric,{})
                metrics[metric]=rate_metric(value.get('numerator'),value.get('denominator'),orders.get('metric_statuses',{}).get(metric,{}).get('complete') is True)
            net=o.get('procurement',{}).get('amount');procurement_ready=orders.get('metric_statuses',{}).get('procurement',{}).get('complete') is True and net is not None
            if procurement_ready:
                net=Decimal(str(net))
                if not net.is_finite():raise ValueError('月采购净额不是有限数值')
            metrics['procurement']=dict(amount=str(net) if procurement_ready else None,complete=procurement_ready,status='负净额待核查' if procurement_ready and net<0 else '已齐备' if procurement_ready else '待来源')
            scores=[];scope=[];week_refs=[];missing=[]
            for week in external['weeks']:
                bound=week['binding'];actual=next((r for r in bound['data']['records'] if r['supplier_no']==no),None) if bound else None
                scope.append(None if not bound else bool(actual))
                if not bound:missing.append(week['start']);scores.append(None)
                elif actual:scores.append(actual['score'])
                week_refs.append(dict(start=week['start'],binding_id=bound['id'] if bound and not bound.get('inline') else None,
                    inline_evidence_id=bound['id'] if bound and bound.get('inline') else None,
                    review_record=actual if bound and bound.get('inline') else None,
                    evidence_start=bound['data'].get('evidence_start') if bound and bound.get('inline') else None,
                    evidence_end=bound['data'].get('evidence_end') if bound and bound.get('inline') else None,
                    feedback_version=week['feedback'],in_scope=None if not bound else bool(actual),score=actual['score'] if actual else None))
            manual=external['manual']
            manual_row=dict(fine='0',review_id=None,month=month,assumed_no_events=True) if manual.get('assumed_no_events') else self.manual.for_report(manual['review_id'],no) if manual['complete'] else dict(fine=None,review_id=None,month=month)
            proof={key:{k:metrics[key].get(k) for k in ('complete','mature','numerator','denominator')} for key in ('shortage','timeliness')}
            timely_basis=o.get('untimely_net_amount') if orders.get('fine_basis_complete') is True and metrics['timeliness']['complete'] else None
            redline_complete=month=='2026-10' or manual.get('redline_clear') is True
            basis=dict(redline_complete=redline_complete,shortage_rate=metrics['shortage']['rate'],monthly_net=str(net) if procurement_ready and net>=0 else None,
                timely_rate=metrics['timeliness']['rate'],untimely_net=timely_basis,
                merchant_refund=metrics['refund']['numerator'] if metrics['refund']['complete'] else None,
                feedback_week_scores=scores,rate_evidence=proof,refund_complete=metrics['refund']['complete'],feedback_complete=not missing,
                feedback_week_starts=points_schedule(month)['week_starts'],feedback_week_scope=scope,feedback_weeks=week_refs)
            core=penalties(*(basis[k] for k in ('shortage_rate','monthly_net','timely_rate','untimely_net','merchant_refund','feedback_week_scores')),rate_evidence=proof)
            fines=combined_fines(core,manual_row['fine']);all_metrics=all(v['complete'] for v in metrics.values())
            financial_complete=fines['total'] is not None and all_metrics and procurement_ready and net>=0 and redline_complete
            rows.append(strings(dict(supplier_no=no,supplier_name=member.get('supplier_name'),owner=member.get('owner'),metrics=metrics,
                fines={**core,'manual':manual_row['fine'],'total':fines['total'] if financial_complete else None},fine_basis=basis,manual_review_id=manual_row['review_id'],
                month_feedback=month_scores[no],missing_feedback_weeks=missing,metrics_complete=all_metrics,
                financial_complete=financial_complete,complete=False,
                corrects=heads.get(no),source_versions=source_versions,rule_version=RULE_VERSION,
                counts=dict(shortage=s.get('merchant_numerator') if metrics['shortage']['complete'] else None,
                    timeliness=o.get('late_sku_count') if metrics['timeliness']['complete'] else None,refund=o.get('merchant_refund_sku_count') if metrics['refund']['complete'] else None))))
        data=dict(month=month,version=VERSION,rule_version=RULE_VERSION,semantic_hash=semantic_hash,cohort=cohort_proof,snapshot=snapshot,source_versions=source_versions,
            feedback_review_evidence=[w['binding'] for w in external['weeks'] if w['binding'] and w['binding'].get('inline')],
            manual_review_evidence=external['manual'],
            external_key=external_key,source_inputs=inputs,supplier_rows=rows,review_only=snapshot.get('purpose')=='review',
            can_approve=snapshot.get('purpose')!='review' and any(v['complete'] for r in rows for v in r['metrics'].values()),
            notice='考核指标标准已生效；本次按48H发货计算十月罚款参考金额。其他待确认条款不阻断指标计算，参考结果不直接入账或生成应缴。' if snapshot.get('purpose')=='review' else '考核指标标准已生效；已齐指标可复核，其他待确认条款不阻断指标计算。全部罚项齐备后统一确认应缴，积分另等完整周成熟。')
        with self.store.connect() as c:c.execute('INSERT OR IGNORE INTO assessment_month_candidates VALUES (?,?,?,?)',(identity,month,encode(data),now()))
        return self.get(identity)

    def get(self,identity):
        with self.store.connect() as c:r=c.execute('SELECT * FROM assessment_month_candidates WHERE id=?',(identity,)).fetchone()
        if not r:raise ValueError('月候选版本不存在')
        result=dict(r);result['data']=json.loads(result.pop('payload'));return result

    def versions(self,month):
        month_bounds(month)
        with self.store.connect() as c:rows=c.execute('SELECT id FROM assessment_month_candidates WHERE month=? ORDER BY rowid DESC',(month,)).fetchall()
        return [self.get(r['id']) for r in rows]

    def reports(self,month):
        month_bounds(month)
        with self.store.connect() as c:rows=c.execute('SELECT * FROM assessment_reports WHERE month=? AND '+REPORT_SCOPE+' ORDER BY rowid DESC',(month,)).fetchall()
        return [{**dict(r),'payload':json.loads(r['payload'])} for r in rows]

    def summary(self,month):
        current=date.fromisoformat(self.today) if self.today else shanghai_clock().date();due=month_bounds(month)[2]+timedelta(days=6)
        reports=self.reports(month);heads={}
        for r in reports:heads.setdefault(r['payload']['supplier_no'],r)
        with self.store.connect() as c:approved={r[0] for r in c.execute('SELECT candidate_id FROM assessment_month_approvals')}
        versions=[dict(id=r['id'],created_at=r['created_at'],supplier_count=len(r['data']['supplier_rows']),approved=r['id'] in approved,
            approval_available=r['data']['can_approve'] and current>=due and r['id'] not in approved) for r in self.versions(month)]
        amounts=[r['payload']['fines']['total'] for r in heads.values()]
        total=str(sum((Decimal(v) for v in amounts),Decimal(0))) if amounts and all(v is not None for v in amounts) else None
        return dict(month=month,candidates=versions,reports=list(heads.values()),supplier_count=len(heads),total_fines=total,
            status='已核准月指标' if heads and all(r['payload']['metrics_complete'] for r in heads.values()) else '部分指标已核准' if heads else '待独立月候选与核准',
            due_date=due.isoformat(),no_automatic_points=True,no_automatic_receivables=True)

    def export(self,month,path,*,candidate_id=None,query=''):
        import xlsxwriter
        month_bounds(month)
        if candidate_id:
            candidate=self.get(candidate_id)
            if candidate['month']!=month:raise ValueError('候选月份与导出月份不一致')
            records=[dict(id=candidate_id,payload=r) for r in candidate['data']['supplier_rows']];scope='未核准候选'
        else:records=self.summary(month)['reports'];scope='已核准报告'
        q=str(query).strip().casefold();records=[r for r in records if not q or q in ((r['payload'].get('supplier_name') or '')+' '+r['payload']['supplier_no']).casefold()]
        with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as wb:
            ws=wb.add_worksheet('月度指标与罚款');headers=['供应商','业务编号','缺品率','缺品率罚款','准时发货率','准时发货率罚款','商责售后退款率','商责售后退款罚款','整月负反馈分','负反馈罚款','采购净额','人工违规罚款','总罚款','报告状态','版本编号'];ws.write_row(0,0,headers);ws.freeze_panes(1,2);ws.set_column(0,len(headers)-1,24)
            sources=wb.add_worksheet('来源与核准');sources.write_row(0,0,['供应商业务编号','月份','类型','核准人','核准依据','前报告','来源版本','缺品分子','缺品分母','准时分子','准时分母','商责分子','商责分母','待评分自然周','人工核对版本'])
            raw=wb.add_worksheet('已保存报告字段');raw.write_row(0,0,['供应商业务编号','版本编号','分段','完整保存JSON（按32000字符分段）']);raw_row=1
            for i,record in enumerate(records,1):
                p=record['payload'];m=p['metrics'];f=p['fines']
                ws.write_row(i,0,[p.get('supplier_name'),p['supplier_no'],m['shortage']['rate'],f['shortage'],m['timeliness']['rate'],f['timeliness'],m['refund']['rate'],f['refund'],p['month_feedback']['score'],f['feedback'],m['procurement']['amount'],f['manual'],f['total'],p.get('status',scope),record['id']])
                sources.write_row(i,0,[p['supplier_no'],month,scope,p.get('approved_by'),p.get('approval_evidence'),p.get('corrects'),encode(p['source_versions']),*[m[k][field] for k in ('shortage','timeliness','refund') for field in ('numerator','denominator')],','.join(p['missing_feedback_weeks']),p.get('manual_review_id')])
                value=encode(p)
                for index,start in enumerate(range(0,len(value),32000),1):raw.write_row(raw_row,0,[p['supplier_no'],record['id'],index,value[start:start+32000]]);raw_row+=1
            sources.freeze_panes(1,0);sources.set_column(0,14,24);raw.set_column(0,2,24);raw.set_column(3,3,90)
        return path

    def approve(self,candidate_id,reviewer,evidence):
        candidate_id=text(candidate_id,'月候选编号');reviewer=text(reviewer,'月报核准人');evidence=text(evidence,'月报核准依据')
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM assessment_month_approvals WHERE candidate_id=?',(candidate_id,)).fetchone()
            if old:return {**dict(old),'payload':json.loads(old['payload'])}
            record=c.execute('SELECT * FROM assessment_month_candidates WHERE id=?',(candidate_id,)).fetchone()
            if not record:raise ValueError('月候选不存在')
            data=json.loads(record['payload']);month=record['month']
            current=date.fromisoformat(self.today) if self.today else shanghai_clock().date()
            if current<month_bounds(month)[2]+timedelta(days=6):raise ValueError('尚未到正式七日观察日，不能提前核准月报告')
            self._assert_cohort(c,month,data['cohort']['sha256'])
            if data['rule_version']!=RULE_VERSION or data['version']!=VERSION or not data['can_approve']:raise ValueError('月候选没有可核准指标或规则版本已变化')
            if self._external_key(self._external(month,data['snapshot']))!=data['external_key']:raise ValueError('外部评分、绑定或人工资料版本已变化，请重新汇合候选')
            report_ids=[]
            for row in data['supplier_rows']:
                previous=c.execute("SELECT id FROM assessment_reports WHERE month=? AND "+REPORT_SCOPE+" AND json_extract(payload,'$.supplier_no')=? ORDER BY rowid DESC LIMIT 1",(month,row['supplier_no'])).fetchone()
                if (previous['id'] if previous else None)!=row['corrects']:raise ValueError('月报前版本已变化，请重新汇合候选，不能覆盖新核准报告')
                identity=digest([candidate_id,row['supplier_no']]);payload=dict(row,month=month,verified=True,month_candidate=candidate_id,approved_by=reviewer,approval_evidence=evidence,
                    status='已核准月指标' if row['metrics_complete'] else '已核准部分指标，缺项继续待来源',points_notice='整月积分依据仍待齐备，未入账')
                c.execute('INSERT INTO assessment_reports VALUES (?,?,?,?,?)',(identity,month,'approved',encode(payload),now()));report_ids.append(identity)
            identity=digest([candidate_id,'approval']);payload=dict(month=month,reviewer=reviewer,evidence=evidence,reports=report_ids,points_posted=False,receivables_confirmed=False)
            c.execute('INSERT INTO assessment_month_approvals VALUES (?,?,?,?)',(identity,candidate_id,encode(payload),now()))
            return dict(id=identity,candidate_id=candidate_id,payload=payload)
