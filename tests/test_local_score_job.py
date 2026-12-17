from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from app.jobs import JobManager, execute_job
from app.storage import ResultStore


def fixture_engine(inputs, folder, **kwargs):
    details = {}
    supply = [dict(supplier_no='S1', identity='partner', **{'牵牛花sku': '1001'})]
    shortage = [dict(supplier_no='S1', identity='partner', **{
        '牵牛花sku': '1001', '计划状态说明': '库存不足', '二级分类': '库存不足'})]
    for role, rows in [('web_supply', supply), ('web_shortage', shortage), ('batch_shortage', [])]:
        path = folder / (role + '.parquet')
        pq.write_table(pa.Table.from_pylist(rows) if rows else pa.table({'supplier_no': pa.array([], type=pa.string())}), path)
        details[role] = str(path)
    return dict(business_date=inputs['business_date'], mapping={'suppliers': {'甲': dict(supplier_no='S1', code='甲', identity='partner')}},
                provenance={}, details=details, metrics=[], supplier_rows=[])


def test_metric_job_publishes_local_score_facts_without_robot(tmp_path):
    from app.score_facts import read_local_facts
    store = ResultStore(tmp_path / 'results.sqlite3')
    manager = JobManager(store, tmp_path)
    job = manager.submit(dict(metric='shortage', business_date='2026-11-19',
                              automation_dashboard_date='2026-11-20'))
    execute_job(store, tmp_path, job['id'], engine=fixture_engine)
    assert manager.get(job['id'])['status'] == 'succeeded'
    batches, meta = read_local_facts(tmp_path, asof='2026-11-20')
    assert len(batches) == 1
    metric, day, rows = batches[0]
    assert metric == 'shortage' and day.isoformat() == '2026-11-20'
    assert rows[0]['supplier_no'] == 'S1' and rows[0]['skus'] == ['1001']
    assert rows[0]['source_result_id'] == manager.get(job['id'])['result_id']


def test_score_refresh_failure_keeps_successful_metric_result(tmp_path, monkeypatch):
    import app.score_facts as facts
    store = ResultStore(tmp_path / 'results.sqlite3')
    manager = JobManager(store, tmp_path)
    job = manager.submit(dict(metric='shortage', business_date='2026-11-19',
                              automation_dashboard_date='2026-11-20'))

    def locked(*args, **kwargs):
        raise OSError('计分文件暂被占用')

    monkeypatch.setattr(facts, 'refresh_local_facts', locked)
    execute_job(store, tmp_path, job['id'], engine=fixture_engine)
    saved = manager.get(job['id'])
    assert saved['status'] == 'succeeded'
    assert store.get_result('shortage', '2026-11-19')['id'] == saved['result_id']
