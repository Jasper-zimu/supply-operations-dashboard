"""正式月报的来源准备状态。日结果只作覆盖参考，不能充当独立月报。"""
from datetime import date, timedelta
import re
from .automation import shanghai_clock


def month_bounds(month):
    if not isinstance(month,str) or not re.fullmatch(r'\d{4}-\d{2}',month):
        raise ValueError('考核月份须为完整YYYY-MM')
    first=date.fromisoformat(month+'-01')
    following=(first.replace(day=28)+timedelta(days=4)).replace(day=1)
    return first,following-timedelta(days=1),following


def points_schedule(month):
    first,last,_=month_bounds(month)
    starts=[];cursor=first
    while cursor<=last:
        if cursor.weekday()==0:starts.append(cursor.isoformat())
        cursor+=timedelta(days=1)
    maturity=date.fromisoformat(starts[-1])+timedelta(days=36)
    return dict(week_starts=starts,earliest_settlement_date=maturity.isoformat(),
                mode='all_owned_weeks_complete_then_single_month_batch',
                notice='月指标和可核定罚款先出；整月积分待所有归属周成熟、依据齐备并核准后统一结算，不分批提前入账。')


def month_status(store,feedback,month,today=None):
    first,last,following=month_bounds(month)
    today=date.fromisoformat(today) if today else shanghai_clock().date()
    due=following+timedelta(days=6)
    saved=store.list_results()
    metrics={}
    for key in ('shortage','timeliness','procurement','refund'):
        dates=sorted({r['business_date'] for r in saved if r['metric']==key and first.isoformat()<=r['business_date']<=last.isoformat()})
        refund_due=following+timedelta(days=2)
        metrics[key]=dict(status=(('待独立月观察日' if today<refund_due else '待独立月观察来源及七日名单') if key=='refund' else '待到期' if today<due else '待来源'),
                          saved_daily_count=len(dates),saved_daily_dates=dates,report_id=None)
        if key=='refund':metrics[key]['source_due_date']=refund_due.isoformat()
    monthly=feedback.latest('month',first.isoformat(),last.isoformat())
    periods=[v for v in feedback.versions() if v['kind']=='period' and v['start'][:7]==month]
    # 同期修订只将最新版用于准备状态；旧版仍在导入历史中可查。
    latest={}
    for v in periods:latest.setdefault((v['start'],v['end']),v)
    points=points_schedule(month)
    points.update(status='待全部周成熟' if today.isoformat()<points['earliest_settlement_date'] else '待完整依据与核准',can_settle=False)
    return dict(month=month,due_date=due.isoformat(),cutoff=None,schedule_status='暂定',
                snapshot_mode='first_validated_complete_batch_on_publication_day',comparison_due_date=(following+timedelta(days=9)).isoformat(),
                schedule_summary='月考核暂定次月7日，冻结当天校验通过的完整双源批次，保留各来源实际时点；未取得来源时待来源，不伪称7日24点状态。',
                comparison=dict(status='待真实双时点来源',primary_day=7,reference_day=10,
                    controls=['计算引擎与规则','供应商名单及负责人','各日关键词版本','P0名单','统计业务周期'],
                    outputs=['分子分母与百分点差','采购及退款金额差','罚款金额和档位变化','供应商及订单SKU差异明细','SRM名单变化的独立影响'],
                    reference_is_ground_truth=False),
                metrics=metrics,feedback=dict(status='已导入，待关联正式主体' if monthly else '待导入',version=monthly['id'] if monthly else None),
                periods=list(latest.values()),can_publish=False,points=points,
                notice='日结果覆盖仅供核查，不代表正式月报。月考核暂定次月7日；完整双源批次、独立月观察及正式月度名单尚未齐备，不能发布考核或积分入账。十月全量真实重跑时对比7日和10日，缺项继续待来源。')
