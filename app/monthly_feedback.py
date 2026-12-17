"""十月显式复核的原始周期评分；仅生成可追溯内联依据，不写业务库。"""
from copy import deepcopy
from datetime import date, timedelta
from hashlib import sha256

from .assessment_rules import VERSION as RULE_VERSION, number, week_changes
from .storage import encode

POLICY='october_review_current_cohort_missing_five_v1'


def review_weeks(feedback_store, month, snapshot):
    if month!='2026-10' or snapshot.get('month')!=month or snapshot.get('purpose')!='review':
        raise ValueError('本次评分补充分仅适用于2026年10月显式复核名单')
    cohort_id=snapshot.get('id')
    roster={}
    for member in snapshot.get('cohort',[]):
        no=member.get('supplier_no')
        if not no or no in roster:raise ValueError('复核名单主体缺失或重复')
        roster[no]=member
    if not cohort_id or not roster:raise ValueError('复核名单缺少冻结版本或有效主体')
    aliases=snapshot.get('score_aliases',{})
    conflicts=snapshot.get('score_alias_conflicts',{})
    weeks=[]
    for slot in ('2026-10-05','2026-10-12','2026-10-19','2026-10-26'):
        start='2026-10-01' if slot=='2026-10-05' else slot
        end=(date.fromisoformat(slot)+timedelta(days=6)).isoformat()
        version=feedback_store.latest('period',start,end)
        week=dict(start=slot,feedback=version['id'] if version else None,binding=None)
        weeks.append(week)
        if version is None:continue
        if version.get('kind')!='period' or version.get('start')!=start or version.get('end')!=end:
            raise ValueError('原评分版本与复核周期不一致')
        data=version.get('data',{})
        raw_scores=data.get('scores')
        if not isinstance(raw_scores,list) or not raw_scores:raise ValueError('空评分不能作为完整导入补5分')
        for count in (data.get('score_count'),version.get('score_count')):
            if isinstance(count,bool) or not isinstance(count,int) or count!=len(raw_scores):
                raise ValueError('原始评分数量与完整导入记录不一致')
        claimed={};outside=[];raw_codes=set()
        for raw in raw_scores:
            code=raw.get('code')
            if not isinstance(code,str) or not code:raise ValueError('原始评分代号缺失')
            if code in raw_codes:raise ValueError('原始评分代号重复')
            raw_codes.add(code)
            score=number(raw.get('score'))
            if score>5:raise ValueError('评分须在0—5分之间')
            if code in conflicts and set(conflicts[code]).intersection(roster):
                raise ValueError('原评分代号命中当前主体冲突：'+code)
            no=aliases.get(code)
            if no in roster:
                if no in claimed:raise ValueError('多个原始评分代号对应同一当前主体：'+no)
                claimed[no]=raw
            else:
                outside.append(dict(**deepcopy(raw),raw_code=code,supplier_no=no,
                                    reason='不在当前冻结名单' if no else '原代号未精确匹配冻结评分别名'))
        records=[]
        for no,member in sorted(roster.items()):
            raw=claimed.get(no)
            record=deepcopy(raw) if raw is not None else {}
            score=raw['score'] if raw is not None else '5'
            record.update(supplier_no=no,supplier_name=member.get('supplier_name'),owner=member.get('owner'),
                          score=score,raw_code=raw['code'] if raw is not None else None,defaulted=raw is None,
                          week_points=str(week_changes(None,None,None,score)['feedback']),
                          source='实际原始周期分' if raw is not None else '本期完整导入、当前冻结名单内未给评分，默认5分')
            records.append(record)
        bound_data=dict(records=records,evidence_start=start,evidence_end=end,cohort_id=cohort_id,
                        feedback_version=version['id'],policy=POLICY,rule_version=RULE_VERSION,
                        outside_scores=outside,actual_count=len(claimed),default_count=len(roster)-len(claimed),
                        score_count=len(raw_scores),posted=False)
        identity=sha256(encode(bound_data).encode()).hexdigest()
        week['binding']=dict(id=identity,inline=True,data=bound_data)
    return weeks
