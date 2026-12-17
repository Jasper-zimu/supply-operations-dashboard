"""订单指标公共输入；各算法仍分别校验实际字段和来源。"""
from datetime import date,timedelta
from pathlib import Path

def validate_order_inputs(inputs):
    result=dict(inputs);metric=result.get('metric')
    if metric not in ('timeliness','procurement','refund'):raise ValueError('订单指标无效')
    for field in ('business_date','observation_date','mapping_date'):
        if not isinstance(result.get(field),str):raise ValueError('缺少日期：'+field)
        date.fromisoformat(result[field])
    day=date.fromisoformat(result['business_date']);observation=date.fromisoformat(result['observation_date'])
    delay={'timeliness':3,'refund':30,'procurement':0}[metric]
    if observation<day+timedelta(days=delay):raise ValueError('待观察：尚未满足该指标观察窗口')
    if observation>date.today():raise ValueError('观察快照日期不能晚于今天')
    required=['orders_path','mapping_path']+(['local_orders_path'] if metric=='procurement' else [])
    if metric=='timeliness':
        from .timeliness import category_assessment_date, daily_assessment_basis
        category_day=category_assessment_date(result['business_date'])
        if category_day and daily_assessment_basis(result['business_date']) == 'pickup48h':
            if not result.get('category_master_path'):raise ValueError('缺少考核日商品主档')
            if result.get('category_master_date')!=category_day.isoformat():raise ValueError('商品主档日期必须为支付日加3天')
            required.append('category_master_path')
    for field in required+['srm_history_path']:
        value=result.get(field)
        if field in required and not value:raise ValueError('缺少输入：'+field)
        if value and (not isinstance(value,str) or not Path(value).is_absolute() or not Path(value).is_file()):raise ValueError('输入不是可读取的绝对文件路径：'+field)
    if metric=='refund':result['batch_date']=(day+timedelta(days=30)).isoformat()
    return result
