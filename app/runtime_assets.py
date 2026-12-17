"""将发布网页保存到业务目录，避免运行中的网页依赖可清理的临时目录。"""
from hashlib import sha256
from pathlib import Path
import json
import os
from uuid import uuid4


def prepare_frontend(source, data_dir):
    source = Path(source).resolve()
    files = {}
    for path in sorted(source.rglob('*')):
        relative = path.relative_to(source)
        if any(part in ('tests', '__pycache__') for part in relative.parts):
            continue
        if path.is_symlink():
            raise ValueError('网页发布资源不能为符号链接')
        if path.is_file():
            files[relative.as_posix()] = path.read_bytes()
    if not files.get('index.html'):
        raise ValueError('网页发布资源缺少首页，停止启动')
    manifest = {name: dict(size=len(data), sha256=sha256(data).hexdigest()) for name, data in files.items()}
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    folder = Path(data_dir).resolve() / 'runtime_assets' / sha256(encoded).hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    # 每次启动核对真实字节；相同版本缓存损坏时从当前EXE修复，不接受损坏缓存。
    for name, data in files.items():
        target = folder / name
        if target.is_symlink() or not target.resolve().is_relative_to(folder.resolve()):
            raise ValueError('网页资源保存路径异常')
        if target.is_file() and sha256(target.read_bytes()).hexdigest() == manifest[name]['sha256']:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + '.' + uuid4().hex + '.tmp')
        with temporary.open('xb') as output:
            output.write(data)
        os.replace(temporary, target)
    receipt = folder / '发布清单.json'
    temporary = receipt.with_suffix('.' + uuid4().hex + '.tmp')
    temporary.write_bytes(encoded)
    os.replace(temporary, receipt)
    return folder
