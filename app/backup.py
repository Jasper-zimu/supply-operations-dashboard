"""完整性备份与隔离恢复；不修改不可变业务记录或正式数据。"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import sqlite3

DIRECTORIES = ('jobs', 'snapshots', 'automation', 'feedback', 'feedback_bindings',
               'manual_violations', 'monthly_preparation', 'monthly_reports',
               'monthly_workflow', 'periods', 'p0_supplements', 'supplier_score', 'pickup_supplements')
FORMAT = 'supply-dashboard-backup-v1'
CHUNK = 4 * 1024 * 1024


def _emit(progress, stage, **values):
    if progress:
        progress(dict(stage=stage, **values))


def _linked(path):
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _root(path):
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        if _linked(part):
            raise ValueError(f'拒绝符号链接或目录联接：{part}')
    return path.resolve()


def _within(path, root):
    return path == root or root in path.parents


def _new_target(path, source):
    target = _root(path)
    if _within(target, source) or _within(source, target):
        raise ValueError('目标与来源目录不得互相包含')
    if target.exists():
        raise ValueError('目标必须是尚不存在的新目录')
    return target


def _excluded(relative):
    parts = [x.lower() for x in relative.parts]
    # 月持久检查点和归档引擎均属于证据；只排除已知的临时工作进程目录。
    if len(parts) >= 3 and parts[0] == 'monthly_workflow' and parts[2] == 'workers':
        return True
    sensitive_names = {'credential', 'credentials', 'private_key', 'private-key',
                       'secret', 'secrets', 'token', 'tokens', 'password', 'passwords',
                       'access_key', 'accesskey', 'access_key_secret', 'accesskeysecret',
                       'oss_credentials', 'oss_secrets', '.ssh'}
    excluded_names = {'exports', 'detail_exports', '__pycache__', '.git', '备份',
                      'backup', 'backups', 'tmp', 'temp', 'test', 'tests', 'test_data', '测试'}
    for part in parts:
        stem = Path(part).stem
        if (part == '.env' or part.startswith('.env.')
                or part in excluded_names or part in sensitive_names or stem in sensitive_names
                or part.startswith(('旧备份', 'id_rsa', 'id_ed25519'))
                or stem.endswith(('_credentials', '-credentials', '_private_key'))
                or part.endswith(('.pem', '.key', '.pfx', '.p12', '.part', '.lock', '.tmp', '.log', '-wal', '-shm', '-journal'))):
            return True
    return False


def _unpublished_shortage_temp(relative):
    """monthly_shortage的NamedTemporaryFile残留，不是已发布日期事实。"""
    parts = [part.lower() for part in relative.parts]
    if len(parts) != 5 or parts[0] != 'monthly_preparation' or parts[2] != 'neutral_shortage':
        return False
    name = parts[-1]
    prefix, marker, suffix = name.partition('.sqlite3')
    return (bool(marker) and prefix.startswith('tmp')
            and suffix in {'', '-journal', '-wal', '-shm', '.tmp.json'})


def _stat(path):
    st = path.stat()
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


def _inventory(source):
    output = {}
    db = source / 'results.sqlite3'
    if not db.is_file() or _linked(db):
        raise ValueError('缺少有效的 results.sqlite3')
    output['results.sqlite3'] = _stat(db)
    for name in DIRECTORIES:
        root = source / name
        if _linked(root):
            raise ValueError(f'拒绝符号链接：{root}')
        if not root.exists():
            continue
        if not root.is_dir():
            raise ValueError(f'持久目录类型错误：{root}')
        for folder, dirs, files in os.walk(root, followlinks=False):
            base = Path(folder)
            for entry in dirs + files:
                p = base / entry
                if _linked(p):
                    raise ValueError(f'拒绝符号链接：{p}')
            dirs[:] = [n for n in dirs if not _excluded((base / n).relative_to(source))]
            for name in files:
                p = base / name
                relative = p.relative_to(source)
                if not _excluded(relative) and not _unpublished_shortage_temp(relative):
                    if not p.is_file():
                        raise ValueError(f'不是普通文件：{p}')
                    output[relative.as_posix()] = _stat(p)
    return output


def _sqlite_wals(source, inventory):
    """所有已选SQLite的WAL都参与停写检查，sidecar本身永不复制。"""
    state = {}
    for relative in inventory:
        if Path(relative).suffix.lower() in {'.sqlite3', '.sqlite', '.db'}:
            wal = source / (relative + '-wal')
            if _linked(wal):
                raise ValueError(f'拒绝SQLite WAL符号链接：{wal}')
            state[relative + '-wal'] = _stat(wal) if wal.exists() else None
    return state


def _hash(path, progress=None, relative=''):
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        while block := handle.read(CHUNK):
            digest.update(block)
            size += len(block)
            _emit(progress, 'hash', path=relative, bytes=size)
    return dict(size=size, sha256=digest.hexdigest())


def _sqlite_check(path, immutable=False):
    uri = path.as_uri() + ('?mode=ro&immutable=1' if immutable else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError(f'SQLite 完整性检查失败：{path}')


def _published_fact(relative):
    parts = Path(relative).parts
    return (len(parts) == 5 and parts[0] == 'monthly_preparation' and parts[2] == 'neutral_shortage'
            and re.fullmatch(r'\d{4}-\d{2}-\d{2}\.sqlite3', parts[4]) is not None)


def _no_active_sidecars(path):
    for suffix in ('-wal', '-journal'):
        sidecar = Path(str(path) + suffix)
        if _linked(sidecar) or (sidecar.exists() and sidecar.stat().st_size):
            raise ValueError(f'认证原件存在非空WAL或回滚日志：{path}')


def _check_immutable(path, relative, expected_hash=None):
    _no_active_sidecars(path)
    proof = _hash(path)
    if expected_hash and proof['sha256'] != expected_hash:
        raise ValueError(f'认证SQLite物理指纹不一致：{relative}')
    _sqlite_check(path, immutable=True)
    receipt = Path(str(path) + '.receipt.json')
    if _published_fact(relative) or receipt.exists():
        if _linked(receipt) or not receipt.is_file():
            raise ValueError(f'认证事实缺少receipt：{relative}')
        cert = json.loads(receipt.read_text(encoding='utf-8-sig'))
        if cert.get('sha256') != proof['sha256']:
            raise ValueError(f'事实receipt与物理原件不一致：{relative}')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            meta = json.loads(conn.execute('SELECT payload FROM metadata').fetchone()[0])
            if cert.get('signature') != meta.get('signature'):
                raise ValueError(f'事实receipt来源签名不一致：{relative}')
            if _published_fact(relative):
                from .monthly_shortage import _facts_hash
                from .storage import encode
                spec = meta.get('input_spec')
                if (not isinstance(spec, dict) or hashlib.sha256(encode(spec).encode()).hexdigest() != meta.get('signature')
                        or any(meta.get(k) != v for k, v in spec.items())
                        or _facts_hash(conn) != meta.get('content_sha256')):
                    raise ValueError(f'事实内容或来源签名不一致：{relative}')
                counts = {k: conn.execute('SELECT COUNT(*) FROM facts WHERE kind=?', (k,)).fetchone()[0]
                          for k in ('supply', 'shortage', 'batch', 'merchant')}
                if counts != meta.get('counts'):
                    raise ValueError(f'事实计数不一致：{relative}')
    return proof


def _immutable_sqlite(relative):
    return relative != 'results.sqlite3' and Path(relative).suffix.lower() in {'.sqlite', '.sqlite3', '.db'}


def _sqlite_backup(source, target):
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            # 备份成为独立单文件，不让只读校验在目标生成WAL/SHM。
            if dst.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise ValueError('无法将SQLite备份固定为独立单文件')
    _sqlite_check(target)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _json_strings(path):
    # 流式识别 JSON 字符串，避免将大型明细 JSON 整体载入内存。
    token = []
    inside = escaped = False
    with path.open(encoding='utf-8-sig') as handle:
        while block := handle.read(CHUNK):
            for char in block:
                if not inside:
                    if char == '"':
                        inside = True
                        token = ['"']
                else:
                    token.append(char)
                    if escaped:
                        escaped = False
                    elif char == '\\':
                        escaped = True
                    elif char == '"':
                        yield json.loads(''.join(token))
                        token = []
                        inside = False
    if inside:
        raise ValueError(f'JSON 字符串未闭合：{path}')


def _validate_references(data, source, selected, progress=None, *, expand=False, wal_state=None):
    pending = list(selected)
    external = set()
    runtime = set()
    def check(value):
        # 仅本源目录内部的绝对文件引用属于备份完整性承诺。
        if not (Path(value).is_absolute() or PureWindowsPath(value).is_absolute()):
            return
        p = Path(value)
        if not p.is_absolute():
            external.add(value)
            return
        # 外部历史路径只登记：先做词法规范，不解析、不读取其链接或文件。
        p = Path(os.path.abspath(p))
        if not _within(p, source):
            external.add(value)
            return
        p = _root(p)
        if not _within(p, source):
            raise ValueError(f'源内引用解析后越界：{value}')
        relative = p.relative_to(source).as_posix()
        if _unpublished_shortage_temp(Path(relative)):
            raise ValueError(f'正式记录引用未发布临时产物，需单独核查：{value}')
        if _excluded(Path(relative)):
            runtime.add(relative)
            return
        if not p.exists():
            raise ValueError(f'必要引用缺失：{value}')
        if p.is_dir():
            return
        if not p.is_file():
            raise ValueError(f'必要引用不是普通文件：{value}')
        if relative not in selected:
            if not expand:
                raise ValueError(f'必要引用不在备份范围：{value}')
            selected[relative] = _stat(p)
            pending.append(relative)
            if wal_state is not None:
                wal_state.update(_sqlite_wals(source, {relative: selected[relative]}))
    for index, relative in enumerate(pending, 1):
        _emit(progress, 'references', path=relative, index=index, total=len(pending))
        p = data / relative
        if _immutable_sqlite(relative):
            _no_active_sidecars(p)
        if p.suffix.lower() in {'.sqlite3', '.sqlite', '.db'}:
            uri = p.as_uri() + ('?mode=ro&immutable=1' if _immutable_sqlite(relative) else '?mode=ro')
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                for (table,) in tables:
                    name = '"' + table.replace('"', '""') + '"'
                    for ordinal, row in enumerate(conn.execute('SELECT * FROM ' + name), 1):
                        if ordinal % 1000 == 0:
                            _emit(progress, 'references', path=relative, table=table, rows=ordinal)
                        for value in row:
                            if isinstance(value, str):
                                try:
                                    obj = json.loads(value)
                                except (ValueError, RecursionError):
                                    check(value)
                                else:
                                    for item in _strings(obj):
                                        check(item)
        elif p.suffix.lower() == '.json':
            for value in _json_strings(p):
                check(value)
    return sorted(external), sorted(runtime)


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def create_backup(source_dir, backup_dir, progress=None):
    """来源必须保持静止；失败目录保留供排查，缺少 manifest.json 表示未完成。"""
    source = _root(source_dir)
    target = _new_target(backup_dir, source)
    base_before = _inventory(source)
    before = dict(base_before)
    # WAL 不复制，但其变化同样意味着备份窗口存在写入。
    wal_before = _sqlite_wals(source, before)
    # 默认目录是起点，递归加入源根内部被正式记录引用的文件。
    for relative in before:
        if _immutable_sqlite(relative):
            _no_active_sidecars(source / relative)
    _validate_references(source, source, before, progress, expand=True, wal_state=wal_before)
    for relative in before:
        if _immutable_sqlite(relative):
            _check_immutable(source / relative, relative)
    # 敏感字段检查在复制前完成；不将凭据写进半成品。
    secret_fields = {'accesskeyid', 'accesskeysecret', 'secretaccesskey', 'apikey', 'apitoken',
                     'password', 'privatekey', 'clientsecret', 'refreshtoken', 'accesstoken'}
    for index, relative in enumerate(before, 1):
        _emit(progress, 'preflight', path=relative, index=index, total=len(before))
        if Path(relative).suffix.lower() == '.json':
            for token in _json_strings(source / relative):
                if token.lower().replace('_', '').replace('-', '') in secret_fields:
                    raise ValueError(f'文件包含敏感字段，请先将凭据移出持久目录：{relative}')
    if (_inventory(source) != base_before
            or any(_stat(source / relative) != state for relative, state in before.items())
            or _sqlite_wals(source, before) != wal_before):
        raise ValueError('来源在预检查期间发生变化，备份不开始')
    target.mkdir(parents=True)
    data = target / 'data'
    data.mkdir()
    entries = []
    for index, relative in enumerate(sorted(before), 1):
        src, dst = source / relative, data / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        _emit(progress, 'copy', path=relative, index=index, total=len(before))
        if _stat(src) != before[relative]:
            raise ValueError(f'来源发生变化：{relative}')
        if _immutable_sqlite(relative):
            _check_immutable(src, relative)
            shutil.copy2(src, dst)
            kind = 'sqlite_immutable'
        elif src.suffix.lower() in {'.sqlite3', '.sqlite', '.db'}:
            _sqlite_backup(src, dst)
            kind = 'sqlite'
        else:
            shutil.copy2(src, dst)
            kind = 'file'
        if _stat(src) != before[relative]:
            raise ValueError(f'来源发生变化：{relative}')
        entries.append(dict(path=relative, kind=kind, mtime_ns=dst.stat().st_mtime_ns, **_hash(dst, progress, relative)))
    for entry in entries:
        if entry['kind'] == 'sqlite_immutable':
            _check_immutable(data / entry['path'], entry['path'], entry['sha256'])
    external, runtime = _validate_references(data, source, before, progress)
    if (_inventory(source) != base_before
            or any(_stat(source / relative) != state for relative, state in before.items())):
        raise ValueError('来源持久文件或引用依赖发生新增、删除或修改，备份不发布')
    if _sqlite_wals(source, before) != wal_before:
        raise ValueError('SQLite WAL 在备份期间变化，备份不发布')
    manifest = dict(format=FORMAT, status='complete', source=str(source),
                    created_at=datetime.now(timezone.utc).isoformat(), files=entries,
                    external_references=external, excluded_runtime_references=runtime,
                    referenced_dependencies=sorted(set(before) - set(base_before)),
                    note='外部路径未备份；异地恢复仅验证文件和数据库，不保证应用可直接运行')
    _write_json(target / 'manifest.json.tmp', manifest)
    (target / 'manifest.json.tmp').replace(target / 'manifest.json')
    _emit(progress, 'complete', total=len(entries))
    return manifest


def _safe_relative(value):
    if not isinstance(value, str) or '\\' in value or ':' in value:
        raise ValueError('清单包含非法路径')
    p = PurePosixPath(value)
    if not value or p.is_absolute() or any(x in {'..', '.'} for x in value.split('/')):
        raise ValueError('清单包含路径穿越')
    return p


def verify_backup(backup_dir, progress=None):
    root = _root(backup_dir)
    manifest_path = root / 'manifest.json'
    if _linked(manifest_path) or not manifest_path.is_file():
        raise ValueError('缺少已完成备份清单')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    return _verify_manifest(root, manifest, progress)


def _verify_manifest(root, manifest, progress=None):
    if manifest.get('format') != FORMAT or manifest.get('status') != 'complete':
        raise ValueError('备份格式无效或未完成')
    expected = set()
    data = root / 'data'
    if _linked(data) or not data.is_dir():
        raise ValueError('缺少备份数据目录')
    for entry in manifest['files']:
        rel = _safe_relative(entry['path']).as_posix()
        if rel in expected:
            raise ValueError('清单路径重复')
        expected.add(rel)
        path = _root(data / rel)
        if not _within(path, data) or not path.is_file():
            raise ValueError(f'备份文件缺失：{rel}')
        if _hash(path, progress, rel) != {k: entry[k] for k in ('size', 'sha256')}:
            raise ValueError(f'备份摘要不匹配：{rel}')
        if 'mtime_ns' in entry and path.stat().st_mtime_ns != entry['mtime_ns']:
            raise ValueError(f'备份文件修改时间不匹配：{rel}')
        if entry['kind'] == 'sqlite_immutable':
            _check_immutable(path, rel, entry['sha256'])
        elif entry['kind'] == 'sqlite':
            _sqlite_check(path)
        elif entry['kind'] != 'file':
            raise ValueError('未知备份文件类型')
    actual = set()
    for folder, dirs, files in os.walk(data, followlinks=False):
        for name in dirs + files:
            if _linked(Path(folder) / name):
                raise ValueError('备份数据包含符号链接')
        actual.update((Path(folder) / n).relative_to(data).as_posix() for n in files)
    if expected != actual or 'results.sqlite3' not in expected:
        raise ValueError('备份文件集合与清单不一致')
    return manifest


def restore_backup(backup_dir, restore_dir, progress=None):
    """恢复到不存在的新目录；不重写数据库或业务 JSON 内的历史绝对路径。"""
    root = _root(backup_dir)
    target = _new_target(restore_dir, root)
    manifest = verify_backup(root, progress)
    original_source = _root(manifest['source'])
    if _within(target, original_source) or _within(original_source, target):
        raise ValueError('隔离恢复目录不得与正式源互相包含')
    target.mkdir(parents=True)
    for entry in manifest['files']:
        relative = _safe_relative(entry['path']).as_posix()
        dst = target / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / 'data' / relative, dst)
        if 'mtime_ns' in entry:
            os.utime(dst, ns=(dst.stat().st_atime_ns, entry['mtime_ns']))
        if _hash(dst, progress, relative) != {k: entry[k] for k in ('size', 'sha256')}:
            raise ValueError(f'恢复文件摘要不匹配：{relative}')
        if 'mtime_ns' in entry and dst.stat().st_mtime_ns != entry['mtime_ns']:
            raise ValueError(f'恢复文件修改时间不匹配：{relative}')
        if entry['kind'] == 'sqlite':
            _sqlite_check(dst)
    for entry in manifest['files']:
        if entry['kind'] == 'sqlite_immutable':
            _check_immutable(target / entry['path'], entry['path'], entry['sha256'])
    record = target / 'restore_record'
    record.mkdir()
    settings = target / 'automation/settings.json'
    original_hash = None
    if settings.exists():
        shutil.copyfile(settings, record / 'automation_settings_original.json')
        original_hash = _hash(settings)
        config = json.loads(settings.read_text(encoding='utf-8-sig'))
        if not isinstance(config, dict):
            raise ValueError('自动化设置格式错误')
    else:
        settings.parent.mkdir(parents=True, exist_ok=True)
        config = {}
    config['enabled'] = False
    _write_json(settings, config)
    _write_json(record / 'restore.json', dict(status='complete', backup=str(root),
                original_automation_settings=original_hash, automation_enabled=False,
                restored_settings=_hash(settings),
                note='隔离完整性演练完成；业务绝对路径未迁移，未验证应用运行'))
    _emit(progress, 'restored', target=str(target))
    return manifest


def refresh_immutable_facts(source_dir, backup_dir, progress=None):
    """停写条件下修复旧备份：重复制嵌套SQLite，仅补其他原件mtime，不重复制原始大文件。"""
    source, root = _root(source_dir), _root(backup_dir)
    if _within(root, source) or _within(source, root):
        raise ValueError('备份与源目录不得互相包含')
    manifest = verify_backup(root, progress)
    if _root(manifest['source']) != source:
        raise ValueError('修复来源与原备份来源不一致')
    before, proofs = {}, {}
    for entry in manifest['files']:
        relative = _safe_relative(entry['path']).as_posix()
        src = _root(source / relative)
        if not _within(src, source) or not src.is_file():
            raise ValueError(f'修复源文件缺失或越界：{relative}')
        before[relative] = _stat(src)
        _emit(progress, 'refresh_preflight', path=relative)
        if _immutable_sqlite(relative):
            proofs[relative] = _check_immutable(src, relative)
        elif relative != 'results.sqlite3':
            proof = _hash(src, progress, relative)
            if proof != {k: entry[k] for k in ('size', 'sha256')}:
                raise ValueError(f'源文件与旧备份不一致，不能补时间或替换：{relative}')
    wal_before = _sqlite_wals(source, before)
    original = root / 'manifest.before_immutable_refresh.json'
    if original.exists():
        raise ValueError('已有修复历史，请核查后使用独立方案，不重复覆盖')
    # 开始变更前撤下成功标记；任何中途异常均不留下成功manifest。
    (root / 'manifest.json').replace(original)
    for entry in manifest['files']:
        relative = entry['path']
        src, dst = source / relative, root / 'data' / relative
        if _stat(src) != before[relative]:
            raise ValueError(f'修复期间源发生变化：{relative}')
        if _immutable_sqlite(relative):
            temp = dst.with_name(dst.name + '.refresh.tmp')
            if temp.exists():
                raise ValueError(f'存在未完成修复文件：{temp}')
            shutil.copy2(src, temp)
            if _hash(temp, progress, relative) != proofs[relative]:
                raise ValueError(f'认证原件修复复制失败：{relative}')
            temp.replace(dst)
            entry.update(kind='sqlite_immutable', **proofs[relative])
        elif relative != 'results.sqlite3':
            # 只补已验证字节完全相同的旧副本时间；不重复制55GB缓存。
            os.utime(dst, ns=(dst.stat().st_atime_ns, before[relative][1]))
        entry['mtime_ns'] = dst.stat().st_mtime_ns
        _emit(progress, 'refresh', path=relative)
    if (any(_stat(source / r) != st for r, st in before.items())
            or _sqlite_wals(source, before) != wal_before):
        raise ValueError('修复窗口中源数据发生变化，不发布清单')
    manifest['immutable_refresh'] = dict(completed_at=datetime.now(timezone.utc).isoformat(),
                                       replaced_sqlites=len(proofs), original_manifest=original.name)
    # 先以候选清单完整校验，成功后才重新原子发布。
    _verify_manifest(root, manifest, progress)
    _write_json(root / 'manifest.json.tmp', manifest)
    (root / 'manifest.json.tmp').replace(root / 'manifest.json')
    _emit(progress, 'complete', total=len(manifest['files']))
    return manifest
