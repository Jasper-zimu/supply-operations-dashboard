"""将只读结果发布为完整版本；来源失败不覆盖上次成功数据。"""
from copy import deepcopy
from hashlib import sha256
import ipaddress
import json
import logging
from pathlib import Path
import re
import shutil
import threading
from uuid import uuid4

from .automation import shanghai_clock
from .storage import encode
from .lan_export import POLICY,build_public_workbook,validate_workbook

VERSION_PATTERN=re.compile(r'[0-9a-f]{64}')


def validate_config(value):
    if not isinstance(value,dict):raise ValueError('内网配置须为对象')
    c=deepcopy(value)
    c.setdefault('enabled',False);c.setdefault('port',8765);c.setdefault('refresh_seconds',60)
    if not isinstance(c['enabled'],bool):raise ValueError('内网启用状态须明确')
    if isinstance(c['port'],bool) or not isinstance(c['port'],int) or not 1024<=c['port']<=65535:raise ValueError('内网端口须在1024—65535之间')
    if isinstance(c['refresh_seconds'],bool) or not isinstance(c['refresh_seconds'],int) or not 30<=c['refresh_seconds']<=3600:raise ValueError('发布检查间隔须在30—3600秒之间')
    networks=c.get('allowed_subnets')
    if not isinstance(networks,list) or not networks:raise ValueError('须指定内网访问网段')
    for raw in networks:
        network=ipaddress.ip_network(raw,strict=True)
        if network.version!=4 or not network.is_private or network.is_loopback or network.prefixlen<8:raise ValueError('只支持明确的IPv4私有内网网段')
    target=Path(c.get('publication_dir',''))
    if not target.is_absolute():raise ValueError('发布目录须为独立绝对路径')
    c['publication_dir']=str(target.resolve())
    from .lan_snapshot import validate_procurement_corrections
    c['procurement_corrections']=validate_procurement_corrections(c.get('procurement_corrections',{}))
    return c


def atomic_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+uuid4().hex+'.tmp')
    try:
        temporary.write_text(encode(value),encoding='utf-8');temporary.replace(path)
    finally:temporary.unlink(missing_ok=True)


class SnapshotPublisher:
    def __init__(self,data_dir,config,*,builder=None,automation_reader=None,workbook_builder=None):
        self.data_dir=Path(data_dir);self.config=validate_config(config)
        self.root=Path(self.config['publication_dir']);self.generations=self.root/'generations'
        self.generations.mkdir(parents=True,exist_ok=True)
        self.builder=builder or self._build;self.automation_reader=automation_reader or self._automation
        self.workbook_builder=workbook_builder or build_public_workbook;self._monthly_cache=None
        self.stop_event=threading.Event();self.lock=threading.Lock();self.thread=None
        try:self._status=json.loads((self.root/'status.json').read_text(encoding='utf-8'))
        except (OSError,ValueError):self._status=dict(last_check=None,last_success=None,error='等待首次数据发布',generation=None,automation={})

    def _build(self):
        from .lan_snapshot import build_snapshot
        return build_snapshot(self.data_dir/'results.sqlite3',self.data_dir/'automation/settings.json',
                              self.config.get('monthly_reference'),
                              procurement_corrections=self.config['procurement_corrections'])

    def _automation(self):
        from .lan_snapshot import get_automation_status
        return get_automation_status(self.data_dir/'results.sqlite3',self.data_dir/'automation/settings.json')

    def current_version(self):
        value=json.loads((self.root/'current.json').read_text(encoding='utf-8')).get('generation','')
        if not isinstance(value,str) or not VERSION_PATTERN.fullmatch(value):raise ValueError('发布版本指针无效')
        return value

    def _folder(self,version):
        if not isinstance(version,str) or not VERSION_PATTERN.fullmatch(version):raise ValueError('发布版本无效')
        target=self.generations/version
        if target.is_symlink() or not target.resolve().is_relative_to(self.generations.resolve()):raise ValueError('发布路径无效')
        return target

    def view(self,version=None):
        # 一个请求固定一次指针，不能把两次更新中的字段拼在一起。
        return json.loads((self._folder(version or self.current_version())/'view.json').read_text(encoding='utf-8'))

    def download(self,version=None):
        folder=self._folder(version or self.current_version())
        if not (folder/'view.json').is_file():raise FileNotFoundError('该发布版本不存在')
        metadata=json.loads((folder/'view.json').read_text(encoding='utf-8'))
        if metadata.get('download_policy')!=POLICY:raise FileNotFoundError('该旧版本不符合内网下载字段标准，请刷新页面')
        target=folder/'monthly.xlsx'
        if not target.is_file() or target.is_symlink():raise FileNotFoundError('该版本没有月度参考下载')
        return target

    def status(self):
        with self.lock:return deepcopy(self._status)

    def refresh(self):
        checked=shanghai_clock().isoformat(timespec='seconds')
        try:
            snapshot=self.builder()
            if not isinstance(snapshot,dict):raise ValueError('发布数据格式无效')
            snapshot=deepcopy(snapshot);snapshot.pop('publication_version',None)
            content=None;digest=None
            assessment=snapshot.get('assessment')
            if assessment is not None:
                key=sha256(encode(assessment).encode()).hexdigest()
                if self._monthly_cache and self._monthly_cache[0]==key:content=self._monthly_cache[1]
                else:
                    content=self.workbook_builder(assessment);validate_workbook(content)
                    self._monthly_cache=(key,content)
                digest=sha256(content).hexdigest()
            semantic={k:v for k,v in snapshot.items() if k!='generated_at'}
            identity=sha256(encode(dict(view=semantic,workbook=digest,download_policy=POLICY)).encode()).hexdigest()
            automation=self.automation_reader()
            folder=self._folder(identity);folder.mkdir(exist_ok=True)
            if not (folder/'view.json').is_file():
                if content is not None:
                    temporary=folder/('monthly.'+uuid4().hex+'.tmp')
                    try:
                        temporary.write_bytes(content)
                        if sha256(temporary.read_bytes()).hexdigest()!=digest:raise ValueError('月参考副本核验失败')
                        temporary.replace(folder/'monthly.xlsx')
                    finally:temporary.unlink(missing_ok=True)
                snapshot.update(publication_version=identity,monthly_download_available=content is not None,download_policy=POLICY)
                atomic_json(folder/'view.json',snapshot)
            atomic_json(self.root/'current.json',dict(generation=identity))
            with self.lock:
                self._status=dict(last_check=checked,last_success=checked,error='',generation=identity,automation=automation)
                status=deepcopy(self._status)
            try:atomic_json(self.root/'status.json',status)
            except OSError:logging.warning('发布版本已成功，状态文件暂不可持久化')
            try:self._trim(identity)
            except OSError:logging.warning('发布版本已成功，旧缓存暂未回收')
            return True
        except Exception as exc:
            logging.warning('内网发布检查未完成：%s',type(exc).__name__)
            with self.lock:
                self._status.update(last_check=checked,error='数据刷新失败，保留上次成功版本；请在本机核查来源及运行状态。')
                status=deepcopy(self._status)
            try:atomic_json(self.root/'status.json',status)
            except OSError:pass
            return False

    def _trim(self,current):
        # 只回收本模块拥有的、固定哈希命名且含发布数据的缓存目录。
        folders=sorted((p for p in self.generations.iterdir() if VERSION_PATTERN.fullmatch(p.name) and p.is_dir() and not p.is_symlink() and (p/'view.json').is_file()),key=lambda p:p.stat().st_mtime_ns,reverse=True)
        keep={p.name for p in folders[:4]}|{current}
        for folder in folders:
            if folder.name in keep:continue
            target=folder.resolve()
            if target.parent!=self.generations.resolve():continue
            try:shutil.rmtree(target)
            except OSError:pass

    def start(self):
        def loop():
            while not self.stop_event.wait(self.config['refresh_seconds']):self.refresh()
        self.thread=threading.Thread(target=loop,daemon=True,name='内网结果发布检查');self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:self.thread.join(8)
