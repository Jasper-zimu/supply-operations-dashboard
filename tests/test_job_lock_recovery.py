from contextlib import contextmanager
import json
import sqlite3
import time

import pytest

from app.jobs import JobManager, execute_job
from app.lan_snapshot import _read_connection
from app.storage import ResultStore


@pytest.fixture
def queue(tmp_path, monkeypatch):
    store = ResultStore(tmp_path / 'results.sqlite3')
    manager = JobManager(store, tmp_path)
    original = store.connect

    @contextmanager
    def short_wait():
        with original() as c:
            c.execute('PRAGMA busy_timeout=50')
            yield c

    monkeypatch.setattr(store, 'connect', short_wait)
    return store, manager


def test_snapshot_reader_does_not_block_job_progress_commit(queue):
    store, manager = queue
    job = manager.submit(dict(metric='timeliness', business_date='2026-11-16'))
    with _read_connection(store.path) as reader:
        assert reader.execute('SELECT status FROM jobs').fetchone()[0] == 'queued'
        with store.connect() as writer:
            writer.execute("UPDATE jobs SET progress='扫描中' WHERE id=?", (job['id'],))
        # 同一快照保持一致，新连接能看到已经提交的写入。
        assert reader.execute('SELECT progress FROM jobs').fetchone()[0] == ''
        assert manager.get(job['id'])['progress'] == '扫描中'


def test_progress_write_lock_does_not_abort_calculation(queue, tmp_path):
    store, manager = queue
    job = manager.submit(dict(metric='timeliness', business_date='2026-11-16'))

    def engine(inputs, output_dir, **kw):
        with sqlite3.connect(store.path) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            kw['progress']('扫描100000行')
        return dict(mapping={}, provenance={}, metrics=[])

    execute_job(store, tmp_path, job['id'], engine=engine)
    assert manager.get(job['id'])['status'] == 'succeeded'
    assert store.get_result('timeliness', '2026-11-16') is not None


def test_failure_survives_locked_status_write_and_restart(queue, tmp_path):
    store, manager = queue
    job = manager.submit(dict(metric='timeliness', business_date='2026-11-16'))
    blocker = sqlite3.connect(store.path)

    def broken(*args, **kw):
        blocker.execute('BEGIN IMMEDIATE')
        raise ValueError('源文件内容异常')

    try:
        execute_job(store, tmp_path, job['id'], engine=broken)
    finally:
        blocker.rollback()
        blocker.close()
    restarted = JobManager(store, tmp_path)
    saved = restarted.get(job['id'])
    assert saved['status'] == 'failed'
    assert '源文件内容异常' in saved['error']
    assert store.get_result('timeliness', '2026-11-16') is None


def test_queue_continues_after_child_failure(queue):
    store, manager = queue
    first = manager.submit(dict(metric='invalid', business_date='2026-11-16'))
    second = manager.submit(dict(metric='invalid', business_date='2026-11-17'))
    manager.start()
    try:
        end = time.monotonic() + 15
        while time.monotonic() < end and manager.get(second['id'])['status'] != 'failed':
            time.sleep(.1)
        assert manager.get(first['id'])['status'] == 'failed'
        assert manager.get(second['id'])['status'] == 'failed'
        assert manager.thread.is_alive()
    finally:
        manager.close()


def test_claim_write_lock_keeps_unstarted_job_queued(queue):
    store, manager = queue
    job = manager.submit(dict(metric='invalid', business_date='2026-11-16'))
    with sqlite3.connect(store.path) as blocker:
        blocker.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            manager._step()
    assert manager.pending is None
    assert manager.get(job['id'])['status'] == 'queued'
    manager._step()
    assert manager.get(job['id'])['status'] == 'failed'


def test_parent_recovers_success_after_terminal_status_write_lock(queue, tmp_path, monkeypatch):
    store, manager = queue
    job = manager.submit(dict(metric='timeliness', business_date='2026-11-16'))
    blocker = sqlite3.connect(store.path)
    original = store.save_result

    def save_then_lock(*args, **kw):
        result = original(*args, **kw)
        blocker.execute('BEGIN IMMEDIATE')
        return result

    monkeypatch.setattr(store, 'save_result', save_then_lock)
    try:
        execute_job(store, tmp_path, job['id'], engine=lambda *a, **kw: dict(mapping={}, provenance={}))
    finally:
        blocker.rollback()
        blocker.close()
    assert manager.get(job['id'])['status'] == 'running'
    manager.pending = job['id']
    manager._step()
    saved = manager.get(job['id'])
    assert saved['status'] == 'succeeded'
    assert saved['result_id'] == store.get_result('timeliness', '2026-11-16')['id']
    assert len(store.list_results()) == 1
