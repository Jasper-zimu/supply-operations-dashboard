"""月订单步骤证书：输入版本不变才恢复，已认证日贡献和最终结果不可覆写。"""
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .inputs import fingerprint
from .monthly_shortage import _take_lock,_release_lock
from .storage import encode

VERSION='monthly-order-run-20261102.1'

class OrderRun:
    def __init__(self,folder,spec):
        self.folder=Path(folder).resolve();self.folder.mkdir(parents=True,exist_ok=True)
        self.path=self.folder/'运行状态.sqlite3';self.handle=None;self.connection=None
        if not self.path.exists() and any(p.name!='.月订单运行.lock' for p in self.folder.iterdir()):raise ValueError('已有输出没有可验证运行状态，不能采用或覆盖')
        self.handle=_take_lock(self.folder/'.月订单运行')
        try:
            self.connection=sqlite3.connect(self.path,timeout=60);self.connection.row_factory=sqlite3.Row
            try:
                tables={r[0] for r in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                previous=self.connection.execute("SELECT payload FROM metadata WHERE key='input'").fetchone() if 'metadata' in tables else None
                steps=self.connection.execute('SELECT COUNT(*) FROM steps').fetchone()[0] if 'steps' in tables else 0
            except sqlite3.DatabaseError as exc:raise ValueError('运行状态损坏，不能采用旧输出') from exc
            others=any(p.name not in ('运行状态.sqlite3','.月订单运行.lock') for p in self.folder.iterdir())
            if previous is None and (others or steps):raise ValueError('旧输出缺少可验证输入状态，不能初始化新认证覆盖')
            if previous is not None and 'steps' not in tables:raise ValueError('已认证运行状态缺少步骤表，不能恢复')
            with self.connection as c:
                c.executescript('''CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,payload TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS steps(kind TEXT NOT NULL,key TEXT NOT NULL,payload TEXT NOT NULL,certificates TEXT NOT NULL,digest TEXT NOT NULL,PRIMARY KEY(kind,key));''')
                for table in ('metadata','steps'):
                    for op in ('UPDATE','DELETE'):c.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'已认证运行步骤不可覆写'); END")
                value=encode(dict(version=VERSION,spec=spec));old=c.execute("SELECT payload FROM metadata WHERE key='input'").fetchone()
                if old and old['payload']!=value:raise ValueError('月运行输入或代码版本已变化，须另存新运行')
                c.execute("INSERT OR IGNORE INTO metadata VALUES ('input',?)",(value,))
        except Exception:self.close();raise

    def __enter__(self):return self
    def __exit__(self,*args):self.close()
    def close(self):
        if self.connection is not None:self.connection.close();self.connection=None
        if self.handle is not None:_release_lock(self.handle);self.handle=None

    def _load(self,kind,key):
        r=self.connection.execute('SELECT * FROM steps WHERE kind=? AND key=?',(kind,key)).fetchone()
        if r is None:return None
        if sha256(encode([kind,key,r['payload'],r['certificates']]).encode()).hexdigest()!=r['digest']:raise ValueError('已认证步骤内容损坏，不能恢复')
        for record in json.loads(r['certificates']):
            try:actual=fingerprint(record['path'],'monthly_run_child')
            except OSError:raise ValueError('已认证步骤明细缺失，不能恢复')
            if actual['sha256']!=record['sha256'] or actual['size']!=record['size']:raise ValueError('已认证步骤明细已变化，不能恢复')
        return json.loads(r['payload'])

    def _save(self,kind,key,value,paths):
        payload=encode(value);certificates=encode([fingerprint(p,'monthly_run_child') for p in paths])
        checksum=sha256(encode([kind,key,payload,certificates]).encode()).hexdigest()
        with self.connection as c:
            old=c.execute('SELECT digest FROM steps WHERE kind=? AND key=?',(kind,key)).fetchone()
            if old and old['digest']!=checksum:raise ValueError('已有已认证步骤不能改写，请另存新运行')
            c.execute('INSERT OR IGNORE INTO steps VALUES (?,?,?,?,?)',(kind,key,payload,certificates,checksum))

    def day(self,metric,business):return self._load('day',metric+'|'+business)
    def save_day(self,metric,business,value,paths):self._save('day',metric+'|'+business,value,paths)
    def artifact(self,key):return self._load('artifact',key)
    def save_artifact(self,key,value,paths):self._save('artifact',key,value,paths)
    def final(self):return self._load('final','result')
    def save_final(self,value,paths):self._save('final','result',value,paths)
    def certified_paths(self):
        paths=set()
        for row in self.connection.execute("SELECT certificates FROM steps WHERE kind!='final'"):
            paths.update(r['path'] for r in json.loads(row[0]))
        return sorted(paths)
