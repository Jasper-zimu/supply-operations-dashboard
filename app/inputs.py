"""输入验证与不可变来源指纹。"""
from datetime import date,timedelta
from hashlib import sha256
from pathlib import Path
import re


def fingerprint(path,role):
    path=Path(path).resolve(); before=path.stat()
    digest=sha256()
    with path.open('rb') as f:
        while chunk:=f.read(8*1024*1024): digest.update(chunk)
    after=path.stat()
    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns): raise ValueError('读取期间输入文件发生变化')
    result=dict(role=role,path=str(path),sha256=digest.hexdigest(),size=after.st_size,mtime_ns=after.st_mtime_ns)
    if path.suffix.lower()=='.json':
        from .source_files import read_manifest
        merged=read_manifest(path)
        if merged:
            result['sources']=[fingerprint(s['path'],s['role']) for s in merged['sources']]
            if any(a['sha256']!=b['sha256'] for a,b in zip(result['sources'],merged['sources'])):
                raise ValueError('合并来源指纹不一致')
    return result


def validate_inputs(inputs):
    result=dict(inputs)
    business=date.fromisoformat(result['business_date'])
    if date.fromisoformat(result['snapshot_date'])!=business+timedelta(days=1): raise ValueError('主档必须使用计划业务日次日快照')
    # 明确携带日期的新日口径用T日货源；未携带的历史/月锁定输入仍按旧合同。
    supply_day=business+timedelta(days=1)
    if 'supply_date' in result:
        if not isinstance(result['supply_date'],str) or result['supply_date']!=business.isoformat():raise ValueError('货源日期必须为计划业务日')
        supply_day=business
    if result.get('p0_month') and result['p0_month']!=business.strftime('%Y-%m'): raise ValueError('P0月份与业务月份不一致')
    if not result.get('mapping_date'): raise ValueError('必须记录用户所选映射清单日期mapping_date')
    date.fromisoformat(result['mapping_date'])
    for role in ('plan','master','supply','rules'):
        path=Path(result[role+'_path']).resolve()
        if not path.is_file(): raise FileNotFoundError(f'{role}输入文件不存在：{path}')
        if role in ('plan','master','supply'):
            match=re.search(r'(20\d{2})[-_]?(\d{2})[-_]?(\d{2})',path.stem)
            if match:
                detected=date(*map(int,match.groups()))
                expected=business if role=='plan' else supply_day if role=='supply' else business+timedelta(days=1)
                if detected!=expected:raise ValueError(f'{role}文件日期{detected}与选定日期{expected}不一致')
        result[role+'_path']=str(path)
    result['mapping_path']=str(Path(result.get('mapping_path') or result['rules_path']).resolve())
    if not Path(result['mapping_path']).is_file(): raise FileNotFoundError('映射文件不存在')
    return result
