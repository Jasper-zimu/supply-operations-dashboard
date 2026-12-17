"""将已保存结果投影成内网公开白名单；不创建业务库、不读取原始明细。"""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
import sqlite3

from .automation import METRICS, dashboard_business_dates, shanghai_clock
from .scoring_policy import START


RUN_STATUSES = frozenset(('waiting', 'preparing', 'queued', 'running', 'succeeded',
                          'completed', 'failed', 'interrupted', 'skipped', 'cancelled'))
METRIC_NUMBERS = ('numerator', 'denominator', 'rate', 'amount')
ASSESSMENT_NUMBERS = ('procurement', 'shortage_rate', 'timely_rate', 'refund_rate',
                      'feedback_deduction', 'feedback_reward', 'shortage_base',
                      'late_base', 'refund_base', 'manual_fine', 'redline_fine')
FINE_KEYS = ('shortage', 'timeliness', 'refund', 'feedback', 'total')
NOTICE = f'按已保存来源展示并标注实际业务日期。自2026-11-20考核日起采用48H准时发货；积分自{START.isoformat()}从100分重新起算，商责售后退款率继续展示。前三项履约违约金按独立月重算结果展示。'
DISPLAY_ROOTS = frozenset(('total','web','partner','link','pending','local','local_store',
    'batch','batch_partner','batch_link','batch_pending','local_store_shortage_count',
    'local_store_supply_count','timeliness','procurement','refund'))
DISPLAY_KEYS = DISPLAY_ROOTS | frozenset(k + '_p0' for k in DISPLAY_ROOTS)
DISPLAY_OFFSETS = dict(shortage=1,timeliness=3,procurement=1,refund=30)


@contextmanager
def _read_connection(db_path):
    connection = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _number(value):
    """保留原有数字文本精度及0；拒绝字典、非有限值和混入的路径。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str) and re.fullmatch(r'-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?', value):
        try:
            if Decimal(value).is_finite():
                return value
        except InvalidOperation:
            pass
    return None


def _text(value):
    # 文本字段也不允许路径/网址/原行JSON泄漏。
    if not isinstance(value, str) or len(value) > 500:
        return None
    if value.startswith(('/', '\\')) or re.search(r'(?:[A-Za-z]:[\\/]|\\\\|https?://|file:|[{}\r\n])', value):
        return None
    return value


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
        return value if parsed.isoformat() == value else None
    except ValueError:
        return None


def _has_table(connection, table):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (table,)).fetchone() is not None


def _automation(connection, settings_path):
    try:
        settings = json.loads(Path(settings_path).read_text(encoding='utf-8-sig'))
        if not isinstance(settings, dict):
            settings = {}
    except FileNotFoundError:
        settings = {}
    start = settings.get('start_time')
    retry = settings.get('retry_minutes')
    output = dict(enabled=settings.get('enabled') is True,
                  start_time=start if isinstance(start, str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', start) else '08:30',
                  retry_minutes=retry if type(retry) is int and 5 <= retry <= 120 else 15,
                  runs=[])
    if not _has_table(connection, 'automation_runs'):
        return output
    has_jobs = _has_table(connection, 'jobs')
    for row in connection.execute('SELECT dashboard_date,metric,payload FROM automation_runs ORDER BY dashboard_date DESC,metric LIMIT 200'):
        if row['metric'] not in METRICS or not _date(row['dashboard_date']):
            continue
        payload = json.loads(row['payload'])
        status = payload.get('status')
        if has_jobs and isinstance(payload.get('job_id'), str):
            job = connection.execute('SELECT status FROM jobs WHERE id=?', (payload['job_id'],)).fetchone()
            if job:
                status = job['status']
        output['runs'].append(dict(dashboard_date=row['dashboard_date'], metric=row['metric'],
                                   status=status if isinstance(status, str) and status in RUN_STATUSES else 'unknown'))
    return output


def get_automation_status(db_path, settings_path):
    """仅发布启停配置和状态枚举，不发布源异常/进度/路径/任务输入。"""
    with _read_connection(db_path) as connection:
        return _automation(connection, settings_path)


def _metric(row):
    dimension = row.get('dimension') if isinstance(row.get('dimension'),dict) else {}
    return dict(key=_text(row.get('key')), label=_text(row.get('label')),
                p0=row.get('p0') is True, unit=row.get('unit') if row.get('unit') in ('money','rate','count') else None,
                parent=_text(row.get('parent')),
                level=row.get('level') if type(row.get('level')) is int and 1 <= row['level'] <= 10 else None,
                dimension={k:_text(dimension[k]) for k in ('identity','category1','category2') if k in dimension},
                **{key: _number(row.get(key)) for key in METRIC_NUMBERS})


def _display_metric(row):
    """只公开已知指标或结构完整的分类，不带任意扩展字段。"""
    key = row.get('key')
    if not isinstance(key,str):
        return False
    if key in DISPLAY_KEYS:
        return True
    dimension = row.get('dimension')
    if not isinstance(dimension,dict) or dimension.get('identity') not in ('partner','link','pending','local'):
        return False
    c1,c2 = (_text(dimension.get(k)) for k in ('category1','category2'))
    if not c1 or not c2:
        return False
    expected = f"category:{dimension['identity']}:{c1}:{c2}"
    return key == expected + ('_p0' if row.get('p0') is True else '') and _text(key) is not None


def _owner_rows(data):
    output = []
    for row in data.get('owner_rows', []):
        if not isinstance(row,dict) or row.get('identity') != 'partner':
            continue
        owner = _text(row.get('owner'))
        if not owner or owner in ('未匹配','待匹配','未知','待核查'):
            continue
        output.append(dict(identity='partner',owner=owner,p0=row.get('p0') is True,
                           **{key:_number(row.get(key)) for key in METRIC_NUMBERS}))
    return output


def _assessment(reference):
    if reference is None:
        return None
    source = json.loads(Path(reference['data_path']).read_text(encoding='utf-8-sig'))
    if source.get('timeliness_basis') != 'shipping48h' or source.get('purpose') not in ('review', '十月罚款参考金额'):
        raise ValueError('月参考来源必须为已核算的48H发货参考结果')
    month = reference.get('month')
    if not isinstance(month, str) or not re.fullmatch(r'\d{4}-\d{2}', month) or not _date(month + '-01'):
        raise ValueError('月参考月份无效')
    rows = []
    for row in source['summary']:
        fines = row.get('fines', {})
        scores = row.get('feedback_scores')
        rows.append(dict(**{key: _text(row.get(key)) for key in ('supplier_no','supplier','owner')},
                         **{key: _number(row.get(key)) for key in ASSESSMENT_NUMBERS},
                         feedback_scores=[_number(v) for v in scores] if isinstance(scores, list) else None,
                         fines={key: _number(fines.get(key)) for key in FINE_KEYS}))
    totals = [r['fines']['total'] for r in rows]
    total = str(sum((Decimal(str(v)) for v in totals), Decimal('0.00'))) if totals and all(v is not None for v in totals) else None
    return dict(month=month, purpose='十月罚款参考金额', timeliness_basis='shipping48h',
                cohort_date=_date(reference.get('cohort_date')),
                order_observation=_date(source.get('source_observation')),
                supplier_count=len(rows), total_fines=total, rows=rows)


def validate_procurement_corrections(value):
    if not isinstance(value, dict) or any(
        _date(day) is None or not isinstance(version, str) or not re.fullmatch(r'[0-9a-f]{32}',version)
        for day, version in value.items()
    ):
        raise ValueError('采购更正须指定业务日和完整结果编号')
    return value


def build_snapshot(db_path, settings_path, monthly_reference=None, today=None, *, procurement_corrections=None):
    """生成 supply-lan-v1；同一事务读取结果和自动状态，失败由发布器保留上版。"""
    if isinstance(today, datetime):
        today = shanghai_clock(today).date().isoformat()
    elif isinstance(today, date):
        today = today.isoformat()
    today = today or shanghai_clock().date().isoformat()
    from .supplier_directory import load_directory
    directory=load_directory(Path(db_path).parent)
    expected = dashboard_business_dates(today)
    days, suppliers = [], []
    latest = {}
    corrections = validate_procurement_corrections(
        {} if procurement_corrections is None else procurement_corrections)
    with _read_connection(db_path) as connection:
        for business, version in corrections.items():
            selected = connection.execute('''SELECT revision FROM results
                WHERE metric='procurement' AND business_date=? AND id=? AND revision>1''',
                (business, version)).fetchone()
            if selected is None:
                raise ValueError('采购更正结果不存在或业务日不匹配')
        from .refund import REFUND_CUTOVER_PAYMENT, REFUND_ENGINE_VERSION
        columns = {r['name'] for r in connection.execute('PRAGMA table_info(results)')}
        p0_column = 'r.p0_version' if 'p0_version' in columns else 'NULL'
        refund_revision = ("MIN(CASE WHEN metric='refund' AND business_date>=? AND rule_version=? "
                           "AND json_extract(data,'$.provenance.observation_date')=date(business_date,'+30 days') "
                           "THEN revision END)" if 'rule_version' in columns else 'NULL')
        from .timeliness import DAILY_ORDER_RULE_PARAMS, daily_order_rule_sql, select_daily_timeliness
        refund_parameters = (REFUND_CUTOVER_PAYMENT, REFUND_ENGINE_VERSION) if 'rule_version' in columns else ()
        shipping_revision = f'MIN(CASE WHEN {daily_order_rule_sql()} THEN revision END)' if 'rule_version' in columns else 'NULL'
        shipping_parameters = DAILY_ORDER_RULE_PARAMS if 'rule_version' in columns else ()
        saved = connection.execute(f'''WITH originals AS (
                SELECT metric,business_date,COALESCE({shipping_revision},{refund_revision},MIN(revision)) AS revision FROM results
                WHERE metric IN ('shortage','timeliness','procurement','refund')
                GROUP BY metric,business_date
            )
            SELECT r.id,r.metric,r.business_date,r.revision,r.data,{p0_column} AS p0_version
            FROM originals o LEFT JOIN json_each(?) c ON o.metric='procurement' AND o.business_date=c.key
            JOIN results r ON r.metric=o.metric AND r.business_date=o.business_date
                AND ((c.value IS NULL AND r.revision=o.revision) OR r.id=c.value)
            ORDER BY o.business_date,o.metric''', (*shipping_parameters, *refund_parameters, json.dumps(corrections)))
        for row in saved:
            business = _date(row['business_date'])
            if business is None:
                raise ValueError('保存结果业务日期无效')
            data = json.loads(row['data'])
            if row['metric']=='timeliness':
                data=select_daily_timeliness(data,Path(db_path).parent,row['id'])
            from .p0_supplements import apply_supplement
            data = apply_supplement(data, Path(db_path).parent, row['id'])
            metric = row['metric']
            dashboard_date = (date.fromisoformat(business) + timedelta(days=DISPLAY_OFFSETS[metric])).isoformat()
            clean = [_metric(item) for item in data.get('metrics', [])
                     if isinstance(item,dict) and _display_metric(item)]
            pro = data.get('provenance', {})
            days.append(dict(date=business, dashboard_date=dashboard_date, metric=metric, result_id=_text(row['id']),
                             revision=row['revision'], metrics=clean, owner_rows=_owner_rows(data),
                             detail_version=[_text(row['id']),_text(pro.get('pickup_candidate_id')),
                                             _text(pro.get('p0_version') or row['p0_version'])]))
            p0_status = pro.get('p0_status')
            if p0_status not in ('已提供','待清单','无名单','未提供','已安装','缺失','不适用'):
                p0_status = '未知'
            latest[metric] = dict(latest_date=business, expected_date=expected[metric],
                                  dashboard_date=dashboard_date,
                                  status='pending_recalculation' if pro.get('pickup_status')=='待重算' else 'current' if business == expected[metric] else 'behind' if business < expected[metric] else 'ahead',
                                  result_id=_text(row['id']), revision=row['revision'],
                                  engine_version=_text(pro.get('engine_version')),
                                  overall=next((r for r in clean if r['key'] == ('total' if metric == 'shortage' else metric)), None),
                                  partner=next((r for r in clean if r['key']=='partner'), None),
                                  batch=next((r for r in clean if r['key']=='batch'), None) if metric=='shortage' else None,
                                  p0_status=p0_status)
            if metric=='timeliness':
                latest[metric].update(timeliness_basis=_text(pro.get('timeliness_basis')),pickup_status=_text(pro.get('pickup_status')))
                days[-1].update(timeliness_basis=_text(pro.get('timeliness_basis')),pickup_status=_text(pro.get('pickup_status')))
            supplier_rows=data.get('supplier_rows', [])
            if directory is not None:supplier_rows=directory.project(supplier_rows,partner_only=True)
            for item in supplier_rows:
                if item.get('identity') != 'partner':
                    continue
                suppliers.append(dict(date=business, dashboard_date=dashboard_date, metric=metric,
                    supplier_no=_text(item.get('supplier_no') or item.get('supplier_code')),
                    supplier=_text(item.get('supplier')), owner=_text(item.get('owner')),
                    p0=item.get('p0') is True, **{key:_number(item.get(key)) for key in METRIC_NUMBERS}))
        automation = _automation(connection, settings_path)
    for metric in METRICS:
        latest.setdefault(metric, dict(latest_date=None, expected_date=expected[metric], status='missing',
                                       result_id=None, revision=None, engine_version=None,
                                       overall=None, partner=None, p0_status='缺失'))
    from .supplier_score import build_score_snapshot
    score_snapshot=build_score_snapshot(db_path,today=today)
    assessment=_assessment(monthly_reference)
    if directory is not None and assessment is not None:
        # 当前看板只展示仍合作主体；原月度参考汇总另存，避免把当前筛选误当成历史重算。
        source_rows=assessment['rows'];source_count=assessment.get('supplier_count');source_total=assessment.get('total_fines')
        assessment['rows']=directory.project(source_rows)
        assessment['supplier_count']=len(assessment['rows'])
        assessment['source_supplier_count']=source_count
        assessment['source_total_fines']=source_total
        totals=[r['fines']['total'] for r in assessment['rows']]
        assessment['total_fines']=str(sum((Decimal(str(v)) for v in totals),Decimal('0.00'))) if totals and all(v is not None for v in totals) else None
    output=dict(schema='supply-lan-v1', generated_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                result_count=len(days), metrics=latest, days=days, suppliers=suppliers,
                automation=automation, assessment=assessment,supplier_assessment=score_snapshot,notice=NOTICE)
    if directory is not None:output['supplier_directory']=directory.metadata()
    return output
