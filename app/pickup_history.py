"""独立48H揽收补算；正式库只读，原日报及显式历史版本不改写。"""
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from .inputs import fingerprint
from .storage import encode
from .timeliness import calculate_timeliness, category_assessment_date, CATEGORY_PICKUP_RULE_VERSION, PICKUP_RULE_VERSION


def _digest(value):
    return sha256(encode(value).encode('utf-8')).hexdigest()


def confirmed_pickup(data):
    pro=data.get('provenance',{})
    business=data.get('business_date') or pro.get('business_date')
    category_day=category_assessment_date(business) if business else None
    expected=CATEGORY_PICKUP_RULE_VERSION if category_day else PICKUP_RULE_VERSION
    return pro.get('timeliness_basis')=='pickup48h' and pro.get('pickup_rule_version')==expected


def _pending(data, reason='历史结果尚未按48H有效揽收重算'):
    result=deepcopy(data)
    result.update(metrics=[],supplier_rows=[],owner_rows=[],details={})
    result.setdefault('provenance',{}).update(pickup_status='待重算',pickup_notice=reason,
        historical_timeliness_basis=data.get('provenance',{}).get('timeliness_basis','legacy_daily'),timeliness_basis=None)
    return result


@lru_cache(maxsize=128)
def _checked_file(path, size, mtime_ns, expected_hash):
    actual=fingerprint(path,'pickup_evidence')
    if (actual['size'],actual['mtime_ns'],actual['sha256'])!=(size,mtime_ns,expected_hash):
        raise ValueError('揽收补算留证文件已变化')
    return True


def _verify(record):
    path=Path(record['path']);stat=path.stat()
    if (stat.st_size,stat.st_mtime_ns)!=(record['size'],record['mtime_ns']):
        raise ValueError('揽收补算留证文件已变化')
    _checked_file(str(path.resolve()),stat.st_size,stat.st_mtime_ns,record['sha256'])


def _candidate(record):
    _verify(record)
    result=json.loads(Path(record['path']).read_text(encoding='utf-8'))
    if result.get('status')!='已重算' or not confirmed_pickup(result.get('data',{})):
        raise ValueError('不是已验证的新揽收口径结果')
    for proof in result['detail_proofs']:
        _verify(proof)
    for proof in result.get('engine_proofs',[]):
        _verify(proof)
    if {p['path'] for p in result['detail_proofs']}!=set(result['data'].get('details',{}).values()):
        raise ValueError('揽收补算明细留证不完整')
    return result


def apply_pickup_supplement(data, folder, result_id):
    """默认展示只接受当前揽收规则；旧口径无补算时返回无数值占位。"""
    if confirmed_pickup(data):
        return data
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',result_id):
        return _pending(data)
    path=Path(folder)/'pickup_supplements'/(result_id+'.json')
    if not path.is_file():
        return _pending(data)
    try:
        pointer=json.loads(path.read_text(encoding='utf-8'))
        result=_candidate(pointer['manifest'])
        if result['source_result_id']!=result_id or result['source_hash']!=_digest(data):
            raise ValueError('揽收补算与原保存结果不一致')
        selected=deepcopy(result['data'])
        selected['provenance'].update(pickup_status='已重算',pickup_candidate_id=result['candidate_id'])
        return selected
    except (OSError,ValueError,KeyError,TypeError):
        return _pending(data,'独立揽收结果缺失或留证校验失败，待重算')


def install_supplement(folder, candidate):
    """只登记独立补算选择，不写results表；历史版本仍可显式查询。"""
    if candidate.get('status')!='已重算':
        raise ValueError('只能选择已重算的揽收候选')
    record=fingerprint(candidate['candidate_path'],'pickup_manifest')
    verified=_candidate(record)
    if _digest(candidate)!=_digest(verified):
        raise ValueError('候选内存内容与保存留证不一致')
    target=Path(folder)/'pickup_supplements'/(candidate['source_result_id']+'.json')
    target.parent.mkdir(parents=True,exist_ok=True)
    value=encode(dict(manifest=record))
    if target.exists() and target.read_text(encoding='utf-8')==value:
        return
    temporary=target.with_suffix('.tmp')
    temporary.write_text(value,encoding='utf-8');temporary.replace(target)


def recalculate_saved_result(database, result_id, output_dir, *, orders_path=None,
                             observation_date=None, source_note=None, progress=None):
    """复用原保存的完整订单源；缺列或源缺失待补源，不从旧筛后明细推算。"""
    database=Path(database).resolve()
    if not database.is_file():
        raise FileNotFoundError('正式结果库不存在')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',result_id):
        raise ValueError('原结果编号无效')
    output_dir=Path(output_dir).resolve()
    if output_dir==database.parent or output_dir in database.parents:
        raise ValueError('候选目录不能是正式数据目录本身或其上级')
    conn=sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON');conn.execute('BEGIN')
        row=conn.execute('SELECT * FROM results WHERE id=? AND metric=?',(result_id,'timeliness')).fetchone()
        if row is None:
            raise ValueError('原揽收指标结果不存在')
        original=json.loads(row['data']);inputs=json.loads(row['inputs'])
        pro=original.get('provenance',{})
        p0=conn.execute('SELECT * FROM p0_versions WHERE month=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
                        (row['business_date'][:7],)).fetchone()
    finally:
        conn.rollback();conn.close()
    inputs={**{k:pro[k] for k in ('observation_date','mapping_date','p0_month') if k in pro},**inputs,
            'business_date':row['business_date']}
    roles=['orders','mapping','srm_history']
    category_day=category_assessment_date(row['business_date'])
    if category_day:
        roles.append('category_master')
        inputs['category_master_date']=category_day.isoformat()
    records={f['role']:f for f in pro.get('files',[]) if f.get('role') in roles}
    pending=dict(status='待补源',source_result_id=result_id,business_date=row['business_date'])
    if orders_path is not None:
        if not observation_date or not source_note:
            raise ValueError('补充订单源必须同时提供实际观察日期和来源说明')
        inputs.update(orders_path=str(Path(orders_path).resolve()),observation_date=observation_date)
    elif observation_date or source_note:
        raise ValueError('观察日期和补源说明须与补充订单源同时提供')
    source_proofs=[]
    for role in roles:
        path=inputs.get(role+'_path') or records.get(role,{}).get('path')
        if not path:
            if role=='srm_history':continue
            return dict(pending,reason='原保存输入缺少'+role+'完整源，待补源')
        if not Path(path).is_file():
            return dict(pending,reason='原保存'+role+'完整源不存在，待补源')
        actual=fingerprint(path,role)
        if not (role=='orders' and orders_path is not None):
            if role not in records or actual['sha256']!=records[role]['sha256']:
                raise ValueError('原保存'+role+'来源指纹不一致，须核对后显式补源')
        inputs[role+'_path']=str(Path(path).resolve());source_proofs.append(actual)
    from .monthly_order_source import FORMAT,view_rows,view_headers
    from .source_files import source_headers
    custom={}
    source=Path(inputs['orders_path'])
    if source.suffix.lower()=='.json':
        value=json.loads(source.read_text(encoding='utf-8'))
        if value.get('format')==FORMAT:
            custom=dict(reader=view_rows,header_reader=view_headers)
    headers=(custom.get('header_reader') or source_headers)(source,['渠道订单编号'])
    if '揽收时间' not in headers:
        return dict(pending,reason='完整订单源缺少揽收时间列，待补充含揽收时间的订单源')
    inputs['p0_version']=p0['id'] if p0 else None
    inputs['p0_month']=row['business_date'][:7]
    engines=[fingerprint(Path(__file__).with_name(n),'engine_source') for n in
             ('pickup_history.py','timeliness.py','shortage.py','inputs.py','xlsx_reader.py','source_files.py','monthly_order_source.py')]
    spec=dict(source_result_id=result_id,source_hash=_digest(original),inputs=inputs,sources=source_proofs,
              p0=None if p0 is None else dict(p0),rule=CATEGORY_PICKUP_RULE_VERSION if category_day else PICKUP_RULE_VERSION,
              engine_hashes=[(Path(e['path']).name,e['sha256']) for e in engines],source_note=source_note)
    identity=_digest(spec);target=output_dir/result_id/identity/'result.json'
    if target.exists():
        return _candidate(fingerprint(target,'pickup_manifest'))
    folder=target.parent
    if folder.exists():
        raise ValueError('已有未完成候选目录，请核查或另选输出目录')
    data=calculate_timeliness(inputs,folder,p0_skus=json.loads(p0['skus']) if p0 else None,
                              progress=progress,assessment_basis='pickup48h',**custom)
    # 归档真实执行源码，避免后续项目更新令本次规则证据丢失。
    import shutil
    archived=[]
    for engine in engines:
        dest=folder/'engines'/Path(engine['path']).name;dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(engine['path'],dest);proof=fingerprint(dest,'engine_source')
        if proof['sha256']!=engine['sha256']:
            raise ValueError('回算期间执行源码发生变化，候选未发布')
        archived.append(proof)
    data['provenance'].update(pickup_supplement_of=result_id,pickup_status='已重算',
        result_kind='独立48H揽收补算；原日报未改写',original_timeliness_basis=pro.get('timeliness_basis','legacy_daily'),
        source_note=source_note or '复用原保存完整订单源及实际观察日',engine_sources=archived)
    candidate=dict(status='已重算',candidate_id=identity,source_result_id=result_id,source_hash=_digest(original),
        business_date=row['business_date'],candidate_path=str(target),data=data,
        detail_proofs=[fingerprint(p,'pickup_detail') for p in data['details'].values()])
    candidate['engine_proofs']=archived
    temporary=target.with_suffix('.tmp');temporary.write_text(encode(candidate),encoding='utf-8');temporary.replace(target)
    return candidate
