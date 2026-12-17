"""已确认规则的纯数值内核；不读取源数据、不写积分或结算账。"""
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP,ROUND_FLOOR,localcontext

D=Decimal
VERSION='assessment-20261112.1'
KEYS=('shortage','timeliness','refund','feedback')
MERCHANT_SHORTAGE_REASONS=('库存不足','sku信息不存在')
MINIMUM_BATCH_REASON='起批量不为1'

def number(value):
    if isinstance(value,bool):raise ValueError('数值不能为布尔值')
    try:r=D(str(value))
    except (ValueError,InvalidOperation):raise ValueError('数值无效')
    if not r.is_finite() or r<0:raise ValueError('数值必须非负且有限，异常数据须核查')
    return r

def money(value):return value.quantize(D('.01'),rounding=ROUND_HALF_UP)

def merchant_reason(reason):
    return str(reason).strip().lower() in (*MERCHANT_SHORTAGE_REASONS,'sku不存在')

def minimum_batch_shortage(text):
    return any(term in text for term in ('小于最小起批量','购买数量不满足批售起批量限制'))

def sku_deductions(shortage,late,refund):
    result={}
    for key,count,unit,cap in [('shortage',shortage,'.5',15),('timeliness',late,'.2',15),('refund',refund,'.05',10)]:
        if count is None:result[key]=None;continue
        n=number(count)
        if n!=n.to_integral_value():raise ValueError('SKU计数必须为非负整数')
        result[key]=min(n*D(unit),D(cap))
    return result

def week_changes(shortage_rate,late_rate,refund_rate,feedback_score,*,rate_evidence=None):
    if rate_evidence is not None and (not isinstance(rate_evidence,dict) or set(rate_evidence)-set(KEYS[:3])):raise ValueError('无业务依据只适用于三项率类指标')
    result={}
    for key,value in zip(KEYS,(shortage_rate,late_rate,refund_rate,feedback_score)):
        proof=(rate_evidence or {}).get(key)
        if proof is not None:
            if not isinstance(proof,dict):raise ValueError('周业务依据格式无效')
            if proof.get('complete') is not True or proof.get('mature') is not True:
                result[key]=None;continue
            n,d=proof.get('numerator'),proof.get('denominator')
            if n is None or d is None:result[key]=None;continue
            n,d=number(n),number(d)
            if d==0:
                if value is not None:raise ValueError('零分母指标须保持空值，不能展示为0%')
                result[key]=D(0) if n==0 else None;continue
            if value is not None:
                exact=n/d
                if abs(number(value)-exact)>D('0.000000000001'):raise ValueError('周指标比例与已核验分子分母不一致')
                value=exact
        if value is None:result[key]=None;continue
        v=number(value)
        if key=='shortage':delta=-5 if v>=D('.05') else 2 if v<D('.01') else 0
        elif key=='timeliness':delta=-5 if v<=D('.97') else 2 if v>=D('.995') else 0
        elif key=='refund':delta=-5 if v>=D('.02') else 2 if v<=D('.005') else 0
        else:
            if v>5:raise ValueError('负反馈分值须在0—5分之间')
            delta=-5 if v<=1 else 2 if v>=4 else 0
        result[key]=D(delta)
    return result

def monthly_points(shortage,late,refund,weeks):
    """weeks必须为已完整核验且去重的本月归属自然周结果；缺失不填0。"""
    base=sku_deductions(shortage,late,refund)
    if any(v is None for v in base.values()):return None
    additions=D(0);weekly=D(0);feedback=D(0)
    for week in weeks:
        if set(week)!=set(KEYS):raise ValueError('每周必须提供四项已核验变动')
        if any(v is None for v in week.values()):return None
        for key,raw in week.items():
            if isinstance(raw,bool):raise ValueError('周积分变动无效')
            delta=D(str(raw))
            if delta not in (D(-5),D(0),D(2)):raise ValueError('周积分变动无效')
            if delta>=0:additions+=delta
            elif key=='feedback':feedback-=delta
            else:weekly-=delta
    feedback=min(feedback,D(10))
    return dict(sku_deductions=base,weekly_deductions=weekly,feedback_deductions=feedback,
                additions=additions,deductions=sum(base.values())+weekly+feedback)

def score_batch(current,additions,deductions):
    current=number(current);additions=number(additions);deductions=number(deductions)
    if current>100:raise ValueError('期初积分必须在0—100分之间')
    raw=current+additions-deductions;balance=max(D(0),min(D(100),raw))
    return dict(opening=current,additions=additions,deductions=deductions,raw_balance=raw,balance=balance,
                boundary_adjustment=balance-raw,excess_reward=max(D(0),raw-100),version=VERSION)

def penalties(shortage_rate,monthly_net,timely_rate,untimely_net,merchant_refund,feedback_week_scores,*,rate_evidence=None):
    result={key:None for key in KEYS}
    if rate_evidence is not None and (not isinstance(rate_evidence,dict) or set(rate_evidence)-{'shortage','timeliness'}):raise ValueError('月无业务免考依据只适用于缺品和准时指标')
    for key,value in (('shortage',shortage_rate),('timeliness',timely_rate)):
        proof=(rate_evidence or {}).get(key)
        if proof is None:continue
        if not isinstance(proof,dict):raise ValueError('月业务依据格式无效')
        if proof.get('complete') is not True or proof.get('mature') is not True or proof.get('numerator') is None or proof.get('denominator') is None:
            if key=='shortage':shortage_rate=None
            else:timely_rate=None
            continue
        n,d=number(proof['numerator']),number(proof['denominator'])
        if d==0:
            if value is not None:raise ValueError('零分母指标须保持空值，不能展示为0%')
            if n==0:result[key]=money(D(0))
        elif value is not None:
            exact=n/d
            if abs(number(value)-exact)>D('0.000000000001'):raise ValueError('月指标比例与已核验分子分母不一致')
            if key=='shortage':shortage_rate=exact
            else:timely_rate=exact
    if shortage_rate is not None and monthly_net is not None:
        rate=number(shortage_rate);amount=number(monthly_net)
        factor=D(0) if rate<=D('.01') else D('.0025') if rate<=D('.03') else D('.005') if rate<=D('.05') else D('.01')
        result['shortage']=money(amount*factor)
    if timely_rate is not None and untimely_net is not None:
        rate=number(timely_rate);amount=number(untimely_net)
        result['timeliness']=money(D(0) if rate>=D('.995') else amount*D('.1'))
    if merchant_refund is not None:result['refund']=money(number(merchant_refund)*D('.1'))
    if feedback_week_scores is not None:
        if not isinstance(feedback_week_scores,(list,tuple)):raise ValueError('负反馈须提供已核验归属周评分列表，不接收整月分')
        if any(v is None for v in feedback_week_scores):result['feedback']=None
        else:
            amount=D(0)
            for value in feedback_week_scores:
                score=number(value)
                if score>5:raise ValueError('负反馈分值须在0—5分之间')
                amount+=D(2000 if score==0 else 1000 if score<=1 else 500 if score<=2 else 0)
            result['feedback']=money(amount)
    result['total']=None if any(v is None for v in result.values()) else sum(result.values())
    return result

def allocate_paid(paid,weights,refunds):
    """实付按原SKU权重分到分；净额最低0，保留成功退款和超额供追溯。"""
    paid=number(paid)
    if paid!=money(paid):raise ValueError('整单实付超出分精度，请核查原始付款依据')
    if not weights or any(not isinstance(k,str) or not k for k in weights):raise ValueError('SKU权重缺失')
    if set(refunds)-set(weights):raise ValueError('退款包含未分配的SKU')
    weights={k:number(v) for k,v in weights.items()};total=sum(weights.values())
    if not total and paid:raise ValueError('整单SKU原金额合计为0，不能分摊')
    cents=int(paid*100)
    with localcontext() as ctx:
        ctx.prec=60
        exact={k:D(cents)*w/total if total else D(0) for k,w in weights.items()}
        assigned={k:int(v.to_integral_value(rounding=ROUND_FLOOR)) for k,v in exact.items()}
        order=sorted(weights,key=lambda k:(-(exact[k]-assigned[k]),k))
        for k in order[:cents-sum(assigned.values())]:assigned[k]+=1
    result={}
    for k in sorted(weights):
        amount=D(assigned[k])/100;refund=number(refunds.get(k,0))
        result[k]=dict(allocated=amount,successful_refund=refund,net=max(D(0),amount-refund),refund_excess=max(D(0),refund-amount))
    return result


def combined_fines(core,manual):
    if not isinstance(core,dict) or not set(KEYS)<=set(core):raise ValueError('须提供四项指标罚款，缺项不可当0')
    if set(core)-set(KEYS)-{'total'}:raise ValueError('尚未接入的罚款项目不能混入看板总罚款')
    parts={k:money(number(core[k])) if core[k] is not None else None for k in KEYS}
    extra=money(number(manual)) if manual is not None else None
    total=None if extra is None or any(v is None for v in parts.values()) else sum(parts.values())+extra
    return dict(indicators=parts,manual=extra,total=total)

def describe_rules():
    from .logic_review import review_checklist
    return dict(version=VERSION,effective_date='2026-10-01',effective_date_notice='总则中的考核指标标准已生效；本次按48H发货计算十月罚款参考金额，其余条款待确认，不影响指标计算。',timeliness_basis='shipping48h',metrics_effective=True,redline_lookback_days=180,monthly_no_violation_confirmation_required=True,opening_points=100,points_min=0,points_max=100,logic_review=review_checklist(),
        monthly_source_notice='月考核暂定次月7日，采用当天校验通过的完整双源批次及实际来源时点；十月全量真实重跑时受控对比7日和10日，缺项待来源。',
        manual_notice='违规涨价、保质期违规按供应商、自然年、类型分别计次；2026-10-01起算，前两次各扣10分，第3次起每次扣20分；已核定违约金各1000元/次，归核定月，纳入总罚款。',
        redline_notice='红线相关罚款和扣分暂不由看板计算，后续有真实案例后再接入；现阶段人工另行处理，原始标记仅留存，不参与计罚、扣分或清退。近半年商品采购金额按180天；商品范围、退款及取数基准日待确认。以后月份经本月无红线确认才计0。',
        zero_business_notice='缺品、准时、商责整周来源齐备且已成熟，分子分母均为0时不奖不扣；指标仍为—。缺来源、未成熟或存在异常分子仍待核查；外部负反馈按原规则处理。',
        zero_business_fine_notice='整月来源齐备且已成熟，缺品或准时分子分母均为0时该项免考、罚款候选0元，比例仍为—；缺源、不成熟或异常分子保持待核定。全部罚项齐备后统一确认应缴。',
        merchant_reasons=list(MERCHANT_SHORTAGE_REASONS),non_merchant_shortage_reasons=[MINIMUM_BATCH_REASON],daily_unchanged=True,
        sku_caps={'shortage':15,'timeliness':15,'refund':10},sku_units={'shortage':'0.5','timeliness':'0.2','refund':'0.05'},
        weekly_deductions_extra=True,feedback_monthly_deduction_cap=10,reward_monthly_cap=None,excess_reward_carried=False,
        feedback_fines=[{'range':'0分','amount':2000},{'range':'(0,1]分','amount':1000},{'range':'(1,2]分','amount':500},{'range':'(2,3)分，仅超标提示','amount':0},{'range':'≥3分','amount':0}],
        feedback_month_assignment='按自然周核定，按周一所在月份归集；整月分只展示，不重复罚款',
        shortage_fine='月商责缺品率≤1%为0；(1%,3%]净采购额×0.25%；(3%,5%]×0.5%；>5%×1%',
        timely_fine='月考核先按支付后48小时内发货判定；按发货时间计算，揽收时间及物流失败描述仅作辅助信息。月准时率≥99.5%为0；不足时未准时SKU净实付合计×10%，各SKU净额最低0',
        allocation='整单实付按SKU数量×采购成本权重分摊，最大余数分配分币尾差，再扣SKU成功退款；各SKU净额最低0，原退款保留、超额另列非阻断调整。整单实付及全部SKU权重均为0时各SKU明确分摊0；正实付但全部权重为0仍待核查。采购负净额沿用原采购口径，不在此截零',
        refund_fine='有效商责退款金额×10%',publication='考核指标标准已生效并接入计算，十月结果用作罚款参考；其他待确认条款不阻断数据计算，未执行真实积分或罚款入账')
