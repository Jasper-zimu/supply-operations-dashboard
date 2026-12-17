"""独立月缺品事实准备进度，只读本机月目录，不借日结果冒充月报。"""
import json
from pathlib import Path
from .assessment_data import month_bounds
from .monthly_shortage import VERSION

def shortage_preparation(data_dir,month):
    first,last,_=month_bounds(month)
    path=Path(data_dir)/'monthly_preparation'/month/'shortage_progress.json'
    expected=(last-first).days+1
    base=dict(version=VERSION,completed_days=0,expected_days=expected,status='待中立事实准备',
              monthly_result='待正式月度名单与完整归并',can_publish=False)
    if not path.is_file():return base
    try:progress=json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError):return {**base,'status':'准备进度待核查'}
    if progress.get('month')!=month:return {**base,'status':'准备月份不一致，待核查'}
    return {**base,'completed_days':len(progress.get('completed_days',{})),
            'status':progress.get('status','待核查'),'current_day':progress.get('current_day'),
            'message':progress.get('message'),'error':progress.get('error')}
