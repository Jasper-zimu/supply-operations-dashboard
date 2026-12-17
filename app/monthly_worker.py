"""可供 spawn 调用的独立月任务；回执、进度与原日报库隔离。"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import time
from types import SimpleNamespace

from .storage import encode


def process_alive(pid, started_at=None):
    """验证存活及可选的系统进程创建时点，避免复用的 PID 被误认。"""
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name != 'nt':
            try:
                os.kill(pid, 0)
            except PermissionError:
                return True
            return True
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            # 无查询权限时保守等待，不能据此启动第二个任务。
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
                return False
            if started_at:
                stamps = [wintypes.FILETIME() for _ in range(4)]
                if not kernel.GetProcessTimes(handle, *(ctypes.byref(s) for s in stamps)):
                    return True
                ticks = (stamps[0].dwHighDateTime << 32) | stamps[0].dwLowDateTime
                actual = ticks / 10000000 - 11644473600
                expected = datetime.fromisoformat(str(started_at).replace('Z', '+00:00'))
                if expected.tzinfo is None:
                    expected = expected.replace(tzinfo=timezone.utc)
                return abs(actual - expected.timestamp()) < 1
            return True
        finally:
            kernel.CloseHandle(handle)
    except (OSError, ValueError, TypeError, OverflowError):
        return False


def _lower_priority():
    try:
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x4000)  # BELOW_NORMAL
        else:
            os.nice(10)
    except (OSError, AttributeError):
        pass


def _atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_text(encode(data), encoding='utf-8')
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _safe_error(exc):
    # 异常消息可能含带凭据的 URL、SQL 或连接配置，禁止直接持久化。
    known = (ValueError, FileNotFoundError, PermissionError, RuntimeError,
             sqlite3.Error, OSError, KeyError, TypeError, InterruptedError)
    name = type(exc).__name__ if isinstance(exc, known) else 'Error'
    return name + ': 月任务未完成，请核查锁定来源、配置及运行条件后重试'


def _guard(task, report):
    waited = False
    while True:
        if task.get('stop_file') and Path(task['stop_file']).exists():
            raise InterruptedError('月任务已请求停止')
        path = task.get('daily_db_path')
        busy = False
        if path and Path(path).is_file():
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True)) as c:
                exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
                busy = bool(exists and c.execute("SELECT 1 FROM jobs WHERE status IN ('queued','running') LIMIT 1").fetchone())
        if not busy:
            if waited:
                report('running', '日任务已结束，月任务继续')
            return
        waited = True
        report('waiting', '日任务优先，月任务等待继续')
        time.sleep(1)


@contextmanager
def _locked_month_inputs(engine, data_dir, month):
    """实际执行已认证旧验证器，保留独立月事实的真实依赖版本。"""
    root = Path(data_dir).resolve()/'monthly_preparation'/month/'locked_engines'
    manifest = root/'manifest.json'
    if not manifest.exists():
        yield
        return
    try:
        record = json.loads(manifest.read_text(encoding='utf-8'))
        source = record['inputs']
        path = Path(source['path']).resolve()
        if (record['month'] != month or path.name != 'inputs.py'
                or not path.is_relative_to(root.resolve())
                or path.parent.name != source['sha256']):
            raise ValueError('月任务锁定验证器路径或月份不一致')
        raw = path.read_bytes()
        if len(raw) != source['size'] or sha256(raw).hexdigest() != source['sha256']:
            raise ValueError('月任务锁定验证器指纹不一致')
    except (KeyError, TypeError, OSError, ValueError) as exc:
        raise ValueError('月任务锁定验证器清单或归档无效') from exc
    # 固定包内模块名，禁止清单指定可执行模块名；执行已经验真的字节，避免复用旧 pyc。
    name = 'app._locked_month_inputs'
    spec = importlib.util.spec_from_file_location(name, path)
    locked = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(name)
    original_validate, original_fingerprint = engine.validate_inputs, engine.fingerprint
    try:
        sys.modules[name] = locked
        exec(compile(raw, str(path), 'exec'), locked.__dict__)
        if not callable(locked.validate_inputs) or not callable(locked.fingerprint):
            raise ValueError('月任务锁定验证器缺少有效接口')
        def fingerprint(input_path, role):
            if role == 'engine_source' and Path(input_path).name == 'inputs.py':
                proof = locked.fingerprint(path, role)
                if proof['sha256'] != source['sha256'] or proof['size'] != source['size']:
                    raise ValueError('月任务锁定验证器读取期间发生变化')
                return proof
            return original_fingerprint(input_path, role)
        engine.validate_inputs = locked.validate_inputs
        engine.fingerprint = fingerprint
        yield
    finally:
        engine.validate_inputs, engine.fingerprint = original_validate, original_fingerprint
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous


@contextmanager
def _fast_fact_reads(engine, guard=None):
    """仅替换本进程引擎的 SQLite 引用；不改引擎源码及签名。"""
    original = engine.sqlite3
    def connect(*args, **kwargs):
        conn = original.connect(*args, **kwargs)
        if args and '?mode=ro' in str(args[0]):
            conn.execute('PRAGMA cache_size=-65536')
            conn.execute('PRAGMA mmap_size=268435456')
        if guard is not None:
            def sql_guard():
                guard()
                return 0
            conn.set_progress_handler(sql_guard, 1000)
        return conn
    engine.sqlite3 = SimpleNamespace(connect=connect)
    try:
        yield
    finally:
        engine.sqlite3 = original


def _proof(result, item):
    from .inputs import fingerprint
    provenance = result['data'].get('provenance', {})
    source = provenance.get('source_batch')
    if not source or not Path(source['path']).is_file():
        return None
    if fingerprint(source['path'], 'batch')['sha256'] != source['sha256']:
        return None
    batch = json.loads(Path(source['path']).read_text(encoding='utf-8'))
    obj = item['supply_object']
    found = next((x for x in batch.get('files', [])
                  if all(x.get(k) == obj.get(k) for k in ('key','etag','size'))), None)
    if not found or not found.get('sha256'):
        return None
    receipts = item['plan_source_receipts']
    plan = {'sha256': receipts[0]['sha256']}
    if len(receipts) == 2:
        plan['sources'] = receipts
    return dict(plan=plan, master={'sha256': item['master_sha256']}, supply={'sha256': found['sha256']})


def _prepare_neutral(task, report):
    from . import monthly_shortage as engine
    from .inputs import fingerprint
    from .remote_sources import RemoteSources
    month = task.get('month', '2026-10')
    if month != '2026-10':
        raise ValueError('本任务仅支持十月来源包')
    data = Path(task['data_dir']).resolve()
    folder = data/'monthly_preparation'/month
    folder.mkdir(parents=True, exist_ok=True)
    def external_alive():
        marker = folder/'neutral_worker.json'
        if not marker.is_file():
            return False
        try:
            record = json.loads(marker.read_text(encoding='utf-8'))
            return process_alive(record.get('pid'), record.get('started_at'))
        except (ValueError, OSError, AttributeError):
            # 未完整写出的外部标记暂时等待，避免竞争。
            return True
    waiting = {'waiting': True, 'message': '已有中立事实任务正在运行，等待其完成'}
    if external_alive():
        return waiting
    try:
        handle = engine._take_lock(folder/'.neutral-task')
    except ValueError:
        return waiting
    try:
        if external_alive():
            return waiting
        package_path = folder/'inputs/十月独立月来源包.json'
        package = json.loads(package_path.read_text(encoding='utf-8'))
        days = package.get('days', [])
        expected = {f'2026-10-{i:02}' for i in range(1,32)}
        if (package.get('month') != month or package.get('confirmed_plan_days') != 31
                or not package.get('rules_locked') or len(days) != 31
                or {x.get('business_date') for x in days} != expected):
            raise ValueError('十月锁定来源包未齐备')
        versions = {x.get('p0_version') for x in days}
        if len(versions) != 1 or not next(iter(versions)):
            raise ValueError('十月P0版本未锁定')
        item = next((x for x in days if x['business_date'] == task.get('day')), None)
        if item is None:
            raise ValueError('未找到指定十月业务日')
        # 直接只读，避免 ResultStore 初始化创建表或触发器。
        with closing(sqlite3.connect((data/'results.sqlite3').as_uri()+'?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute('SELECT * FROM p0_versions WHERE id=?', (item['p0_version'],)).fetchone()
            if row is None or row['month'] != month:
                raise ValueError('锁定P0清单不存在或月份不一致')
            skus = json.loads(row['skus'])
            if not skus or any(x.get('p0_source_hash') != row['source_hash'] for x in days):
                raise ValueError('锁定P0清单内容或来源不一致')
            candidates = [dict(x) for x in conn.execute("SELECT * FROM results WHERE metric='shortage' AND business_date=? ORDER BY revision DESC", (item['business_date'],))]
        package_hash = fingerprint(package_path, 'package')['sha256']
        engine_hash = fingerprint(engine.__file__, 'engine')['sha256']
        digest = sha256((package_hash + engine_hash).encode()).hexdigest()[:20]
        outputs = folder/'neutral_shortage'/digest
        outputs.mkdir(parents=True, exist_ok=True)
        output = outputs/(item['business_date']+'.sqlite3')
        index = folder/'shortage_progress.json'
        progress = dict(month=month, status='中立事实准备中', completed_days={},
                        engine_sha256=engine_hash, package_sha256=package_hash,
                        current_day=item['business_date'], error=None)
        if index.is_file():
            saved = json.loads(index.read_text(encoding='utf-8'))
            if saved.get('package_sha256') == package_hash and saved.get('engine_sha256') == engine_hash:
                progress['completed_days'] = saved.get('completed_days', {})
        def save(message):
            _guard(task, report)
            progress['message'] = '中立事实单日处理进行中'
            _atomic_json(index, progress)
            report('running', message)
        try:
            with _fast_fact_reads(engine, guard=lambda: _guard(task, report)):
                save('检查锁定来源及可复用中立事实')
                result = None
                if output.is_file():
                    result = {**engine._read(output), 'path': str(output), 'reused': True}
                    if (result.get('business_date') != item['business_date']
                            or result.get('p0_version') != item['p0_version']
                            or result.get('p0_sha256') != sha256(encode(sorted(set(map(str, skus)))).encode()).hexdigest()
                            or result.get('ordered_rules_sha256') != item['ordered_rules_sha256']
                            or result.get('engine_sha256') != engine_hash):
                        raise ValueError('已有中立事实与锁定来源包不一致')
                else:
                    for candidate in candidates:
                        candidate['data'] = json.loads(candidate['data'])
                        expected_sources = _proof(candidate, item)
                        if expected_sources:
                            result = engine.prepare_from_saved(candidate, output, expected_sources,
                                item['ordered_rules_sha256'], item['p0_version'], p0_skus=skus)
                        if result is not None:
                            break
                    if result is None:
                        save('取得锁定首批货源并准备单日中立事实')
                        config = json.loads((data/'automation/settings.json').read_text(encoding='utf-8'))
                        sources = RemoteSources(config, data/'automation')
                        sources.connect()
                        supply, receipt = sources.acquire(item['supply_object'], save)
                        result = engine.prepare_day({**item, 'supply_path': str(supply), 'source_supplement': receipt}, output, p0_skus=skus, progress=save)
            metadata = {k: result[k] for k in ('business_date','counts','signature')}
            metadata.update(path=str(output), source_result_id=result.get('source_result_id'),
                            reused=result.get('reused', False), reused_saved_details=result.get('reused_saved_details', False))
            progress['completed_days'][item['business_date']] = metadata
            progress['status'] = '中立事实已齐，待正式月度名单' if len(progress['completed_days']) == 31 else '部分中立事实已准备'
            save('该日中立事实已保存；未发布月度报告')
            return metadata
        except Exception as exc:
            progress.update(status='准备失败，已完成事实保留', error=_safe_error(exc), message='核查后使用相同锁定来源重试')
            _atomic_json(index, progress)
            raise
    finally:
        engine._release_lock(handle)



def _order_certificates(output_dir):
    """保留各已认证步骤的原摘要，交由控制器核验当前文件。"""
    path = (Path(output_dir)/'运行状态.sqlite3').resolve()
    certificates = {}
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as conn:
        for kind, key, payload, raw, digest in conn.execute('SELECT kind,key,payload,certificates,digest FROM steps'):
            if sha256(encode([kind, key, payload, raw]).encode()).hexdigest() != digest:
                raise ValueError('月订单步骤证书内容已变化')
            for record in json.loads(raw):
                name = str(Path(record['path']).resolve())
                previous = certificates.get(name)
                if previous and any(previous[k] != record[k] for k in ('sha256', 'size')):
                    raise ValueError('月订单同一文件存在冲突证书')
                certificates[name] = record
    return [certificates[name] for name in sorted(certificates)]


def execute_month_task(task):
    """执行一个月任务，返回可 JSON 编码的结果；不把缺失来源视为零。"""
    return _execute(task, lambda status, message: None)


def _execute(task, report):
    _lower_priority()
    _guard(task, report)
    def progress(message):
        _guard(task, report)
        report('running', message)
    kind = task.get('kind')
    if kind == 'neutral':
        from . import monthly_shortage as engine
        with _locked_month_inputs(engine, task['data_dir'], task.get('month', '2026-10')):
            result = _prepare_neutral(task, report)
    elif kind == 'shortage':
        from . import monthly_shortage as engine
        with _locked_month_inputs(engine, task['data_dir'], task['month']), _fast_fact_reads(engine, guard=lambda: _guard(task, report)):
            from .monthly_review_shortage import summarize_month
            result = summarize_month(task['month'], task['fact_paths'], task['cohort_path'])
    elif kind == 'orders':
        from .monthly_orders import calculate_month_orders
        result = calculate_month_orders(task['month'], task['batches'], task['cohort_path'], task['output_dir'],
            p0_skus=task.get('p0_skus'), p0_version=task.get('p0_version'), metrics=task.get('metrics'),
            partition_cache=task.get('partition_cache'), progress=progress)
        result = {**result, 'certified_child_files': _order_certificates(task['output_dir'])}
    elif kind == 'comparison':
        from .monthly_workflow import build_comparison
        result = build_comparison(task, progress=progress)
    else:
        raise ValueError('不支持的月任务类型')
    return json.loads(encode(result))


def worker_entry(task, output_path):
    """进程入口：仅写安全进度与原子 JSON 回执，不抛出带配置的异常。"""
    output_path = Path(output_path)
    progress_path = output_path.with_suffix('.progress.json')
    def report(status, message):
        # 引擎/远程下载回调可能包含来源 URL 或密钥；只接受固定工作消息。
        safe = {'waiting': '月任务正在等待其他任务完成',
                'running': '正在处理独立月任务', 'completed': '月任务已完成',
                'failed': '月任务未完成，请核查来源和运行条件'}
        _atomic_json(progress_path, dict(status=status, message=safe.get(status, '正在处理独立月任务'),
                     updated_at=datetime.now(timezone.utc).isoformat(), pid=os.getpid()))
    try:
        report('running', '')
        result = _execute(task, report)
        _atomic_json(output_path, {'ok': True, 'result': result})
        report('waiting' if result.get('waiting') else 'completed', '')
    except Exception as exc:
        _atomic_json(output_path, {'ok': False, 'error': _safe_error(exc)})
        report('failed', '')
