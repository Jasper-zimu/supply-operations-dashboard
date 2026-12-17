"""由看板原始明细产生独立积分事实；不访问机器人台账。"""
from datetime import date, datetime, timedelta, timezone
from contextlib import closing
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .timeliness import confirmed_daily_shipping
from .automation import shanghai_clock
from .assessment_rules import MINIMUM_BATCH_REASON, minimum_batch_shortage
from .scoring_policy import START
from .shortage_revocations import in_window, read_shortage_revocations, revocation_version, revoked_shortage

RULE_VERSION = 'local-score-facts-20261119.2'
METRIC_RULE_VERSIONS = {'shortage': RULE_VERSION, 'late': 'local-score-facts-shipping-20261201.1'}
OFFSETS = {'shortage': 1, 'late': 3}
SOURCE_METRICS = {'shortage': 'shortage', 'late': 'timeliness'}


def _day(value=None):
    return date.fromisoformat(value) if isinstance(value, str) else value or shanghai_clock().date()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _path(folder):
    return Path(folder) / 'supplier_score' / 'facts.sqlite3'


def fact_rule_version(metric, business, revocations):
    version = METRIC_RULE_VERSIONS.get(metric)
    if metric == 'shortage':
        digest = revocation_version(in_window(revocations, business, business))
        if digest:
            return version + ':' + digest
    return version


def _readonly(path):
    # WAL数据库即便mode=ro也会写共享内存文件；读取端只读原子发布的单文件快照。
    payload = Path(path).read_bytes()
    conn = sqlite3.connect(':memory:')
    conn.deserialize(payload)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


def _publish_snapshot(path):
    target = path.with_name('facts.read.sqlite3')
    temporary = path.with_name('facts.read.' + uuid4().hex + '.tmp')
    try:
        # 锁定发布次序，避免并发刷新用旧快照覆盖新批次。
        with closing(sqlite3.connect(path, timeout=30)) as lock, lock:
            lock.execute('BEGIN IMMEDIATE')
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)) as source:
                with closing(sqlite3.connect(temporary, timeout=30)) as snapshot:
                    source.backup(snapshot)
                    snapshot.execute('PRAGMA journal_mode=DELETE')
            deadline = time.monotonic() + 30
            while True:
                try:
                    temporary.replace(target)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.01)
    finally:
        temporary.unlink(missing_ok=True)


def _metadata(batches, checks, today):
    sources = {}
    for metric, offset in OFFSETS.items():
        expected = (today - timedelta(days=offset)).isoformat()
        match = next((b for b in batches if b['metric'] == metric and b['assessment_date'] == today.isoformat()), None)
        check = checks.get(metric, {})
        status = 'error' if check.get('assessment_date') == today.isoformat() and check.get('error') else 'current' if match else 'waiting'
        sources[metric] = dict(status=status, expected_date=expected, expected_business_date=expected,
            business_date=match['business_date'] if match else None,
            source_result_id=match['result_id'] if match else None,
            result_id=match['result_id'] if match else None,
            audit=json.loads(match['audit']) if match else {},
            fingerprint=match['fingerprint'] if match else None,
            detail_proofs=json.loads(match['proofs']) if match else [],
            last_checked=check.get('checked_at'), error=check.get('error') if status == 'error' else None)
    states = [s['status'] for s in sources.values()]
    state = 'current' if all(s == 'current' for s in states) else 'error' if 'error' in states else 'partial' if 'current' in states else 'waiting'
    batch_sources = {}
    for batch in batches:
        batch_sources.setdefault(batch['assessment_date'], {})[batch['metric']] = dict(business_date=batch['business_date'], source_result_id=batch['result_id'])
    return dict(status=state, source_date=max((b['assessment_date'] for b in batches), default=None), asof=today.isoformat(), assessment_start=START.isoformat(), batch_sources=batch_sources,
        rule_version=RULE_VERSION, sources=sources, metric_status=sources,
        last_checked=max((c.get('checked_at', '') for c in checks.values()), default=None),
        errors=[dict(metric=m, message=s['error']) for m, s in sources.items() if s['error']])


def read_local_facts(data_dir, asof=None, *, refresh=None, revocations=None):
    """只读既存事实。不存在时不创建目录、数据库或其他文件。"""
    today = _day(asof)
    path = _path(data_dir).with_name('facts.read.sqlite3')
    if not path.is_file():
        return [], _metadata([], {}, today)
    try:
        if revocations is None:
            revocations = read_shortage_revocations(data_dir)
        with closing(_readonly(path)) as conn:
            batches = [dict(r) for r in conn.execute('SELECT * FROM batches WHERE assessment_date BETWEEN ? AND ? ORDER BY assessment_date,metric', (START.isoformat(), today.isoformat()))
                       if r['rule_version'] == fact_rule_version(r['metric'], r['business_date'], revocations)]
            checks = {r['metric']:dict(r) for r in conn.execute('SELECT * FROM checks')}
        from .weekly_shipping import effective_batch, public_refresh, read_refresh
        registry = read_refresh(data_dir) if refresh is None else refresh
        batches = [effective_batch(batch, registry) for batch in batches]
        meta = _metadata(batches, checks, today)
        meta['shipping_refresh'] = public_refresh(registry)
        meta['refreshed_details'] = {b['assessment_date']: b['refreshed_detail'] for b in batches if 'refreshed_detail' in b}
        meta['batch_proofs'] = {b['assessment_date']: {'late': json.loads(b['proofs'])} for b in batches if 'refreshed_detail' in b}
        return [(b['metric'], date.fromisoformat(b['assessment_date']), json.loads(b['rows_json'])) for b in batches], meta
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        checks = {m:dict(assessment_date=today.isoformat(), error='本地事实读取快照不可用，等待后台恢复') for m in OFFSETS}
        return [], _metadata([], checks, today)


def _number(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('明细金额无效') from None
    if not result.is_finite() or result < 0:
        raise ValueError('明细金额无效')
    return result


def extract_result(result, metric, revocations=()):
    """只读提取单个已保存结果，返回事实行、批次审计、无路径来源指纹。"""
    import pyarrow.parquet as pq
    data = result['data']
    if data.get('business_date') != result['business_date']:
        raise ValueError('结果与明细业务日期不一致')
    if metric == 'late' and not confirmed_daily_shipping(data):
        raise ValueError('缺少已确认48H准时发货结果')
    roles = {'shortage': ('web_shortage', 'batch_shortage', 'web_supply'), 'late': ('timeliness_orders',)}[metric]
    details = data.get('details', {})
    if any(not details.get(role) for role in roles):
        raise ValueError('缺少必需原始明细')
    groups = {}
    audit = dict(missing_supplier_no=0, missing_sku=0, excluded_force=0, scanned_rows=0)
    proofs = []
    for role in roles:
        path = Path(details[role])
        digest = sha256()
        try:
            before = path.stat()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            parquet = pq.ParquetFile(path)
            required = {'supplier_no', 'identity', '牵牛花sku' if metric == 'shortage' else 'mtSku'}
            if metric == 'shortage' and role != 'web_supply':
                required.add('计划状态说明')
            elif metric == 'late':
                required.add('备注状态')
            if parquet.metadata.num_rows and not required.issubset(parquet.schema_arrow.names):
                raise ValueError('原始明细字段不完整')
            for batch in parquet.iter_batches(batch_size=50000):
                for r in batch.to_pylist():
                    audit['scanned_rows'] += 1
                    if r.get('identity') != 'partner':
                        continue
                    if metric == 'shortage' and role != 'web_supply':
                        text = str(r.get('计划状态说明') or '')
                        category = str(r.get('货源异常分类') or r.get('二级分类') or '')
                        if '强凑过高' in text or '强凑过高' in category:
                            audit['excluded_force'] += 1
                            continue
                        minimum = minimum_batch_shortage(text)
                        if role == 'batch_shortage' and not minimum:
                            continue
                    no = str(r.get('supplier_no') or '').strip()
                    if not no:
                        raise ValueError('有效考核明细缺少供应商编号，待归属核对')
                    sku = str(r.get('牵牛花sku' if metric == 'shortage' else 'mtSku') or '').strip()
                    if not sku:
                        raise ValueError('有效考核明细缺少SKU，待原始明细核对')
                    if r.get('business_date') and r['business_date'] != result['business_date']:
                        raise ValueError('原始明细业务日期错误')
                    g = groups.setdefault(no, dict(skus=set(), supply=set(), total=set(), n=Decimal(0), d=Decimal(0),
                                                 timeout=0, unshipped=0, net_paid=Decimal(0), amount_known=True, amount_complete=True))
                    if metric == 'shortage':
                        if role == 'web_supply':
                            g['supply'].add(sku)
                            continue
                        g['total'].add(sku)
                        merchant = not minimum and category.strip() != MINIMUM_BATCH_REASON and (
                            any(v in text.casefold() for v in ('sku信息不存在', '库存不足', '该商品仅剩'))
                            or category.casefold() in ('货源异常--sku不存在', '货源异常--库存不足'))
                        if merchant and not revoked_shortage(revocations, r):
                            g['skus'].add(sku)
                    elif metric == 'late':
                        status = r['备注状态']
                        if status not in ('准时发货', '超时发货', '延迟未发'):
                            raise ValueError('发货明细状态无效')
                        g['d'] += 1
                        g['n'] += int(status == '准时发货')
                        if sku and status in ('超时发货', '延迟未发'):
                            g['skus'].add(sku)
                            g['timeout'] += int(status == '超时发货')
                            g['unshipped'] += int(status == '延迟未发')
                            net_paid = r.get('SKU净实付金额')
                            if net_paid in (None, ''):
                                g['amount_known'] = False
                            else:
                                g['net_paid'] += _number(net_paid)
                            g['amount_complete'] &= r.get('金额状态') == '完整'
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError('提取期间原始明细发生变化')
            proofs.append(dict(role=role, sha256=digest.hexdigest(), size=before.st_size, mtime_ns=before.st_mtime_ns, rows=parquet.metadata.num_rows))
        except OSError:
            raise ValueError('原始明细不可读取') from None
    rows = []
    rule_version = fact_rule_version(metric, result['business_date'], revocations)
    for no, g in sorted(groups.items()):
        detail = {}
        if metric == 'shortage':
            n, d = len(g['skus']), len(g['supply'])
            detail = dict(original_denominator=d, effective_total_shortage=len(g['total']), denominator_fallback=d == 0 and bool(g['total']))
            if detail['denominator_fallback']:
                d = len(g['total'])
                detail['fallback_reason'] = '供给为0，以有效总缺品SKU（含明确最小起批量）替代考核分母'
        else:
            n, d = int(g['n']), int(g['d'])
            detail = dict(timeout_count=g['timeout'], unshipped_count=g['unshipped'],
                          late_net_paid=format(g['net_paid'], '.2f') if g['amount_known'] else None,
                          late_amount_status='完整' if g['amount_complete'] else '待核查')
        rows.append(dict(supplier=no, supplier_no=no, skus=sorted(g['skus']), numerator=n, denominator=d,
            business_date=result['business_date'], source_result_id=result['id'],
            rule_version=rule_version, audit=detail))
    return rows, audit, proofs


def refresh_local_facts(store, today=None):
    """最小原结果版本只读提取，独立库以事务发布不可变批次。"""
    today = _day(today)
    revocations = read_shortage_revocations(store.path.parent)
    path = _path(store.path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 首次并发初始化时journal_mode的锁升级不总是遵守busy_timeout。
    deadline = time.monotonic() + 30
    while True:
        try:
            with closing(sqlite3.connect(path, timeout=30)) as initializer:
                if initializer.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'wal':
                    initializer.execute('PRAGMA journal_mode=WAL')
            break
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc).lower() or time.monotonic() >= deadline:
                raise
            time.sleep(.05)
    with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
        conn.executescript('''CREATE TABLE IF NOT EXISTS batches (
            metric TEXT NOT NULL,assessment_date TEXT NOT NULL,business_date TEXT NOT NULL,
            result_id TEXT NOT NULL,rule_version TEXT NOT NULL,rows_json TEXT NOT NULL,
            audit TEXT NOT NULL,fingerprint TEXT NOT NULL,proofs TEXT NOT NULL,created_at TEXT NOT NULL,
            PRIMARY KEY(metric,assessment_date,rule_version));
            CREATE TABLE IF NOT EXISTS checks (metric TEXT PRIMARY KEY,assessment_date TEXT NOT NULL,
                checked_at TEXT NOT NULL,error TEXT);''')
        for operation in ('UPDATE', 'DELETE'):
            conn.execute(f'''CREATE TRIGGER IF NOT EXISTS immutable_batches_{operation}
                BEFORE {operation} ON batches BEGIN SELECT RAISE(ABORT,'积分事实批次不可修改'); END''')
    # ResultStore默认会应用已验证的48H独立补算选择；只在尚未缓存时读取。
    originals = {}
    for ref in store.list_results():
        if ref['metric'] not in SOURCE_METRICS.values():
            continue
        key = (ref['metric'], ref['business_date'])
        if key not in originals or ref['revision'] < originals[key]['revision']:
            originals[key] = ref
    errors = {}
    for (source_metric, business), ref in sorted(originals.items()):
        metric = next(k for k, v in SOURCE_METRICS.items() if v == source_metric)
        assessment = date.fromisoformat(business) + timedelta(days=OFFSETS[metric])
        if not START <= assessment <= today:
            continue
        result = None
        if metric == 'late':
            result = store.get_result(source_metric, business)
            if not result or not confirmed_daily_shipping(result['data']):
                continue
            ref = result
        rule_version = fact_rule_version(metric, business, revocations)
        with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
            exists = conn.execute('SELECT result_id FROM batches WHERE metric=? AND assessment_date=? AND rule_version=?', (metric, assessment.isoformat(), rule_version)).fetchone()
        if exists:
            if exists[0] != ref['id']:
                errors[metric] = '已保存事实与原结果编号冲突'
            continue
        try:
            result = result or store.get_result(source_metric, business)
            if not result or result['id'] != ref['id']:
                raise ValueError('原结果编号不一致')
            rows, audit, proofs = extract_result(result, metric, in_window(revocations, business, business))
            fingerprint = sha256(_json(dict(result_id=result['id'], rule_version=rule_version, proofs=proofs)).encode()).hexdigest()
            with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('INSERT OR IGNORE INTO batches VALUES (?,?,?,?,?,?,?,?,?,?)', (metric, assessment.isoformat(), business, result['id'], rule_version, _json(rows), _json(audit), fingerprint, _json(proofs), _now()))
        except Exception as exc:
            # 不把第三方异常中的本机路径带入公开状态。
            safe_errors = ('结果与明细业务日期不一致', '缺少已确认48H准时发货结果', '缺少必需原始明细',
                '原始明细字段不完整', '有效考核明细缺少供应商编号，待归属核对',
                '有效考核明细缺少SKU，待原始明细核对', '原始明细业务日期错误',
                '发货明细状态无效', '明细金额无效', '提取期间原始明细发生变化', '原始明细不可读取', '原结果编号不一致')
            errors[metric] = str(exc) if isinstance(exc, ValueError) and str(exc) in safe_errors else '原始事实提取失败，需核查明细和规则'
    with closing(sqlite3.connect(path, timeout=30)) as conn, conn:
        for metric in OFFSETS:
            conn.execute('INSERT OR REPLACE INTO checks VALUES (?,?,?,?)', (metric, today.isoformat(), _now(), errors.get(metric)))
    _publish_snapshot(path)
    return read_local_facts(store.path.parent, today)[1]
