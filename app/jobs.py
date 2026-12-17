"""持久任务队列；计算在独立进程串行执行，网页线程只查询状态。"""
import json
import logging
import multiprocessing
import sqlite3
from pathlib import Path
import threading
import traceback
from uuid import uuid4
from .storage import ResultStore, now, encode


def _write_outcome(data_dir, job_id, **outcome):
    folder=Path(data_dir)/'jobs'/job_id
    folder.mkdir(parents=True,exist_ok=True)
    target=folder/'outcome.json';temporary=target.with_suffix('.tmp')
    temporary.write_text(encode(outcome),encoding='utf-8');temporary.replace(target)


def _apply_outcome(store, job_id, outcome):
    with store.connect() as conn:
        conn.execute('''UPDATE jobs SET status=?,result_id=?,progress=?,error=?,updated_at=?
            WHERE id=? AND status IN ('queued','running')''',
            (outcome['status'],outcome.get('result_id'),outcome.get('progress',''),
             outcome.get('error'),now(),job_id))


def _clear_outcome(path):
    try:path.unlink(missing_ok=True)
    except OSError:logging.warning('任务终态已写回，恢复文件暂未清理')


def _record_outcome(store, data_dir, job_id, **outcome):
    # 先持久化独立终态；状态写回失败由父进程或下次启动恢复。
    _write_outcome(data_dir,job_id,**outcome)
    try:
        _apply_outcome(store,job_id,outcome)
        _clear_outcome(Path(data_dir)/'jobs'/job_id/'outcome.json')
    except sqlite3.OperationalError:
        logging.exception('任务终态暂不可写回，已保留独立恢复记录')


def execute_job(store, data_dir, job_id, engine=None):
    try:
        with store.connect() as conn:
            row=conn.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
            conn.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?",(now(),job_id))
        inputs=json.loads(row['inputs'])
        if engine is None:
            metric=inputs.get('metric','shortage')
            if metric=='shortage':
                from .shortage import calculate_shortage
                engine=calculate_shortage
            elif metric=='timeliness':
                from functools import partial
                from .timeliness import calculate_timeliness, daily_assessment_basis
                engine=partial(calculate_timeliness, assessment_basis=daily_assessment_basis(inputs['business_date']))
            elif metric=='procurement':
                from .procurement import calculate_procurement
                engine=calculate_procurement
            elif metric=='refund':
                from .refund import calculate_refund
                engine=calculate_refund
            else:raise ValueError('指标类型无效')
        p0=store.get_p0(inputs['p0_version']) if inputs.get('p0_version') else None
        def progress(*args, **kw):
            message=' '.join(str(v) for v in args) or str(kw)
            try:
                with store.connect() as conn:
                    conn.execute('PRAGMA busy_timeout=250')
                    conn.execute('UPDATE jobs SET progress=?,updated_at=? WHERE id=?',(message[-2000:],now(),job_id))
            except sqlite3.OperationalError as exc:
                if 'locked' not in str(exc).lower() and 'busy' not in str(exc).lower():raise
                logging.warning('进度暂不可写入，计算继续')
        output_dir=Path(data_dir)/'jobs'/job_id
        output_dir.mkdir(parents=True,exist_ok=True)
        data=engine(inputs,output_dir,p0_skus=p0['skus'] if p0 else None,progress=progress)
        if inputs.get('metric','shortage')=='shortage' and inputs.get('supply_date'):
            data['provenance'].update(supply_date=inputs['supply_date'],master_date=inputs['snapshot_date'],daily_source_policy='计划T、货源T、主档T+1')
        if inputs.get('source_manifest_path'):
            from .inputs import fingerprint
            data['provenance'].update(source_batch=fingerprint(inputs['source_manifest_path'],'自动来源批次'),
                source_merge_engine=fingerprint(Path(__file__).with_name('source_files.py'),'双源读取引擎'),
                dashboard_date=inputs.get('automation_dashboard_date'),
                result_kind='日自动化新日期结果；归属按保存SRM业务日历史核验')
        mapping=store.save_mapping(data['mapping'])
        result=store.save_result(inputs.get('metric','shortage'),inputs['business_date'],data,mapping,data['provenance'].get('engine_version',inputs.get('metric','shortage')+'-20261028-v1'),
            data['provenance'],p0_version=inputs.get('p0_version'),correction=inputs.get('correction',False))
        _record_outcome(store,data_dir,job_id,status='succeeded',result_id=result,progress='计算完成')
        # 日指标与本地计分同一出数链路；计分暂不可用时保留已成功指标，后台重试。
        try:
            from .score_facts import refresh_local_facts
            refresh_local_facts(store,today=inputs.get('automation_dashboard_date'))
        except Exception:
            logging.exception('指标已保存，看板本地积分更新未完成，后台将继续重试')
    except Exception as e:
        error=f'计算失败：{e}'
        output_dir=Path(data_dir)/'jobs'/job_id; output_dir.mkdir(parents=True,exist_ok=True)
        (output_dir/'error.log').write_text(traceback.format_exc(),encoding='utf-8')
        _record_outcome(store,data_dir,job_id,status='failed',error=error)


def _worker(db_path,data_dir,job_id):
    try:execute_job(ResultStore(db_path),Path(data_dir),job_id)
    except Exception:
        # windowed EXE没有stderr；不让multiprocessing的异常打印再触发弹窗。
        folder=Path(data_dir)/'jobs'/job_id;folder.mkdir(parents=True,exist_ok=True)
        (folder/'error.log').write_text(traceback.format_exc(),encoding='utf-8')
        _write_outcome(data_dir,job_id,status='failed',error='计算进程异常，详见本机任务日志')


class JobManager:
    def __init__(self,store,data_dir):
        self.store=store; self.data_dir=Path(data_dir)
        self.stop_event=threading.Event(); self.thread=None; self.process=None; self.pending=None
        with store.connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY,status TEXT NOT NULL,
                inputs TEXT NOT NULL,progress TEXT NOT NULL DEFAULT '',error TEXT,result_id TEXT,
                created_at TEXT NOT NULL,updated_at TEXT NOT NULL)''')
        with store.connect() as conn:
            running=[r['id'] for r in conn.execute("SELECT id FROM jobs WHERE status='running'")]
        for identity in running:self._finalize(identity)

    def submit(self,inputs,*,only_missing=False):
        identity=uuid4().hex
        with self.store.connect() as conn:
            if only_missing:
                conn.execute('BEGIN IMMEDIATE')
                metric=inputs.get('metric','shortage');day=inputs['business_date']
                if conn.execute('SELECT 1 FROM results WHERE metric=? AND business_date=?',(metric,day)).fetchone():return None
                for row in conn.execute("SELECT * FROM jobs WHERE status IN ('queued','running')"):
                    old=json.loads(row['inputs'])
                    if old.get('metric','shortage')==metric and old.get('business_date')==day:return self.get(row['id'])
            conn.execute('INSERT INTO jobs(id,status,inputs,created_at,updated_at) VALUES (?,?,?,?,?)',(identity,'queued',encode(inputs),now(),now()))
        return self.get(identity)

    def get(self,identity):
        with self.store.connect() as conn: row=conn.execute('SELECT * FROM jobs WHERE id=?',(identity,)).fetchone()
        return {**dict(row),'inputs':json.loads(row['inputs'])} if row else None

    def list(self):
        with self.store.connect() as conn:
            rows=conn.execute('SELECT * FROM jobs ORDER BY created_at DESC,rowid DESC LIMIT 200').fetchall()
        return [{**dict(row),'inputs':json.loads(row['inputs'])} for row in rows]

    def start(self):
        self.thread=threading.Thread(target=self._loop,daemon=True,name='计算任务队列'); self.thread.start()

    def _loop(self):
        while not self.stop_event.is_set():
            try:self._step()
            except Exception:
                logging.exception('任务队列本轮检查失败，稍后继续恢复')
                self.stop_event.wait(1)

    def _finalize(self, identity):
        path=self.data_dir/'jobs'/identity/'outcome.json'
        outcome=json.loads(path.read_text(encoding='utf-8')) if path.is_file() else dict(
            status='interrupted',error='计算进程中断，未发布结果')
        _apply_outcome(self.store,identity,outcome)
        _clear_outcome(path)

    def _step(self):
        if self.pending:
            self._finalize(self.pending);self.pending=None
        with self.store.connect() as conn:
            row=conn.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY created_at,rowid LIMIT 1").fetchone()
        if row:
            identity=row['id']
            with self.store.connect() as conn: conn.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?",(now(),identity))
            self.pending=identity
            try:
                self.process=multiprocessing.get_context('spawn').Process(target=_worker,args=(str(self.store.path),str(self.data_dir),identity))
                self.process.start()
                while self.process.is_alive() and not self.stop_event.wait(.2): pass
                if self.stop_event.is_set() and self.process.is_alive(): self.process.terminate()
                self.process.join()
            except Exception as e:
                _write_outcome(self.data_dir,identity,status='failed',error=f'计算进程启动失败：{e}')
            finally: self.process=None
            self._finalize(identity);self.pending=None
        else: self.stop_event.wait(.2)

    def close(self):
        self.stop_event.set()
        if self.thread: self.thread.join(timeout=10)
