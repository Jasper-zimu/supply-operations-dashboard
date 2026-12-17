import importlib
import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sqlite3

import pytest
from tests.test_monthly_shortage import inputs
from app.inputs import fingerprint
from app.storage import ResultStore, encode


def module():
    return importlib.import_module('app.monthly_worker')


def package(tmp_path):
    store = ResultStore(tmp_path/'results.sqlite3')
    p0 = store.save_p0('2026-10', ['1'], 'p0-source')
    rows=[]
    for day in range(1,32):
        item=inputs(tmp_path/f'in{day}',f'2026-10-{day:02}')
        item.update(p0_version=p0,p0_source_hash='p0-source',master_sha256=fingerprint(item['master_path'],'master')['sha256'],
                    ordered_rules_sha256=__import__('hashlib').sha256(encode(__import__('app.shortage',fromlist=['load_rules']).load_rules(item['rules_path'])).encode()).hexdigest(),plan_source_receipts=[fingerprint(item['plan_path'],'plan')],
                    supply_object={'key':f'supply{day}','etag':'one','size':10})
        rows.append(item)
    path=tmp_path/'monthly_preparation/2026-10/inputs/十月独立月来源包.json'
    path.parent.mkdir(parents=True)
    path.write_text(encode(dict(month='2026-10',confirmed_plan_days=31,rules_locked=True,days=rows)),encoding='utf-8')
    return path, rows


def test_entry_returns_safe_error_and_progress_without_secrets(tmp_path):
    m=module();out=tmp_path/'receipt.json'
    m.worker_entry({'kind':'orders','month':'2026-10','batches':{},'cohort_path':'https://example.invalid/source.json?password=dummy-test-value','output_dir':str(tmp_path)},str(out))
    raw=out.read_text(encoding='utf-8');r=json.loads(raw)
    assert r['ok'] is False and r['error'].startswith(('FileNotFoundError:', 'ValueError:', 'OSError:'))
    assert 'secret' not in raw and 'password' not in raw
    progress=json.loads(out.with_suffix('.progress.json').read_text(encoding='utf-8'))
    assert progress['status']=='failed'


def test_process_identity_rejects_wrong_creation_time():
    m=module()
    assert m.process_alive(os.getpid())
    assert not m.process_alive(-1)
    if os.name=='nt':
        assert not m.process_alive(os.getpid(),(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())


def test_external_worker_prevents_neutral_access_even_without_package(tmp_path):
    m=module();folder=tmp_path/'monthly_preparation/2026-10';folder.mkdir(parents=True)
    (folder/'neutral_worker.json').write_text(encode({'pid':os.getpid()}),encoding='utf-8')
    result=m.execute_month_task({'kind':'neutral','month':'2026-10','day':'2026-10-01','data_dir':str(tmp_path)})
    assert result['waiting'] is True
    assert not (tmp_path/'results.sqlite3').exists()


def test_neutral_one_day_and_reuse_without_remote_connection(tmp_path,monkeypatch):
    m=module();path,rows=package(tmp_path)
    import app.remote_sources as remote
    class Source:
        def __init__(self,*args): pass
        def connect(self): pass
        def acquire(self,obj,progress):
            assert obj['key']=='supply1'
            return Path(rows[0]['supply_path']), {'kind':'test'}
    monkeypatch.setattr(remote,'RemoteSources',Source)
    settings=tmp_path/'automation/settings.json';settings.parent.mkdir();settings.write_text('{}',encoding='utf-8')
    task={'kind':'neutral','month':'2026-10','day':'2026-10-01','data_dir':str(tmp_path)}
    before=(tmp_path/'results.sqlite3').read_bytes()
    result=m.execute_month_task(task)
    assert result['business_date']=='2026-10-01' and result['counts']['supply']==0
    assert len(list(path.parents[1].glob('neutral_shortage/*/*.sqlite3')))==1
    class Forbidden:
        def __init__(self,*args): raise AssertionError('重复事实不应连接远端')
    monkeypatch.setattr(remote,'RemoteSources',Forbidden)
    assert m.execute_month_task(task)['reused'] is True
    assert (tmp_path/'results.sqlite3').read_bytes()==before
    progress=json.loads((path.parents[1]/'shortage_progress.json').read_text(encoding='utf-8'))
    assert set(progress['completed_days'])=={'2026-10-01'}


def test_missing_p0_stops_before_source_acquisition(tmp_path):
    m=module();path,_=package(tmp_path)
    with sqlite3.connect(tmp_path/'results.sqlite3') as c:
        c.execute('DROP TRIGGER immutable_p0_versions_DELETE');c.execute('DELETE FROM p0_versions')
    with pytest.raises(ValueError,match='P0'):
        m.execute_month_task({'kind':'neutral','month':'2026-10','day':'2026-10-01','data_dir':str(tmp_path)})
    assert not list(path.parents[1].glob('neutral_shortage/*/*.sqlite3'))


def test_global_lock_defers_different_day(tmp_path):
    m=module();folder=tmp_path/'monthly_preparation/2026-10';folder.mkdir(parents=True)
    import app.monthly_shortage as engine
    handle=engine._take_lock(folder/'.neutral-task')
    try:
        assert m.execute_month_task({'kind':'neutral','day':'2026-10-02','data_dir':str(tmp_path)})['waiting']
    finally:engine._release_lock(handle)


def test_stop_file_produces_safe_failure(tmp_path):
    m=module();stop=tmp_path/'stop';stop.touch();output=tmp_path/'result.json'
    m.worker_entry({'kind':'neutral','data_dir':str(tmp_path),'stop_file':str(stop)},output)
    assert json.loads(output.read_text(encoding='utf-8'))['ok'] is False


def test_spawn_entry_writes_atomic_wait_receipt(tmp_path):
    import multiprocessing
    m=module();folder=tmp_path/'monthly_preparation/2026-10';folder.mkdir(parents=True)
    (folder/'neutral_worker.json').write_text(encode({'pid':os.getpid()}),encoding='utf-8')
    output=tmp_path/'spawn-result.json'
    child=multiprocessing.get_context('spawn').Process(target=m.worker_entry,args=({'kind':'neutral','day':'2026-10-01','data_dir':str(tmp_path)},str(output)))
    child.start();child.join(15)
    try:
        assert child.exitcode==0
        receipt=json.loads(output.read_text(encoding='utf-8'))
        assert receipt['ok'] and receipt['result']['waiting']
        assert json.loads(output.with_suffix('.progress.json').read_text(encoding='utf-8'))['status']=='waiting'
    finally:
        if child.is_alive():child.terminate();child.join()


def test_saved_detail_source_proof_prevents_download(tmp_path,monkeypatch):
    m=module();package_path,rows=package(tmp_path)
    from openpyxl import load_workbook
    from app.shortage import calculate_shortage
    import app.monthly_shortage as engine
    item=rows[0]
    wb=load_workbook(item['rules_path']);ws=wb.create_sheet('供应商映射');ws.append(['供应商名称','所属供应商编码','负责人']);ws.append(['甲店','XNS-1','负责人']);wb.save(item['rules_path']);wb.close()
    item['rules_sha256']=fingerprint(item['rules_path'],'rules')['sha256']
    package_path.write_text(encode(dict(month='2026-10',confirmed_plan_days=31,rules_locked=True,days=rows)),encoding='utf-8')
    # 按实际归档验证器与指纹生成历史明细，确保 prepare_from_saved 也使用同一依赖。
    locked_inputs(tmp_path)
    import app.shortage as daily_engine
    with m._locked_month_inputs(engine,tmp_path,'2026-10'), monkeypatch.context() as scoped:
        scoped.setattr(daily_engine,'validate_inputs',engine.validate_inputs)
        scoped.setattr(daily_engine,'fingerprint',engine.fingerprint)
        data=calculate_shortage({**item,'mapping_date':'2026-10-02'},tmp_path/'daily-details',p0_skus=['1'])
    batch=tmp_path/'batch.json'
    batch.write_text(encode({'files':[{**item['supply_object'],'sha256':fingerprint(item['supply_path'],'supply')['sha256']}]}),encoding='utf-8')
    data['provenance']['source_batch']=fingerprint(batch,'batch')
    store=ResultStore(tmp_path/'results.sqlite3');mapping=store.save_mapping({'id':'test'})
    result_id=store.save_result('shortage','2026-10-01',data,mapping,'rules',{},p0_version=item['p0_version'])
    def forbidden(*a,**kw):raise AssertionError('来源已证实的保存明细不应扫描原Excel')
    monkeypatch.setattr(engine,'iter_rows',forbidden)
    before=(tmp_path/'results.sqlite3').read_bytes()
    result=m.execute_month_task({'kind':'neutral','day':'2026-10-01','data_dir':str(tmp_path)})
    assert result['reused_saved_details'] and result['source_result_id']==result_id
    assert (tmp_path/'results.sqlite3').read_bytes()==before


def test_incomplete_source_package_does_not_create_zero_facts(tmp_path):
    m=module();path,rows=package(tmp_path)
    path.write_text(encode(dict(month='2026-10',confirmed_plan_days=30,rules_locked=True,days=rows[:-1])),encoding='utf-8')
    with pytest.raises(ValueError,match='来源包'):
        m.execute_month_task({'kind':'neutral','day':'2026-10-01','data_dir':str(tmp_path)})
    assert not list(path.parents[1].glob('neutral_shortage/*/*.sqlite3'))


def test_missing_locked_p0_source_hash_is_not_assumed_verified(tmp_path):
    m=module();path,rows=package(tmp_path)
    del rows[0]['p0_source_hash']
    path.write_text(encode(dict(month='2026-10',confirmed_plan_days=31,rules_locked=True,days=rows)),encoding='utf-8')
    with pytest.raises(ValueError,match='P0'):
        m.execute_month_task({'kind':'neutral','day':'2026-10-01','data_dir':str(tmp_path)})


def test_comparison_uses_guarded_subprocess_dispatch(tmp_path,monkeypatch):
    m=module();import app.monthly_workflow as workflow
    def build(task,progress=None):
        assert task['primary']['id']=='seven'
        progress('安全比较阶段')
        return {'complete':True,'code_identity':task['code_identity']}
    monkeypatch.setattr(workflow,'build_comparison',build,raising=False)
    result=m.execute_month_task({'kind':'comparison','primary':{'id':'seven'},'code_identity':'code-v1'})
    assert result=={'complete':True,'code_identity':'code-v1'}


def test_fact_read_sql_guard_can_stop_an_inflight_scan(tmp_path):
    m=module();import app.monthly_shortage as engine
    path=tmp_path/'facts.sqlite3'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE facts(n)');c.executemany('INSERT INTO facts VALUES (?)',[(i,) for i in range(2000)])
    calls=[]
    def guard():
        calls.append(True)
        raise InterruptedError('停止')
    with m._fast_fact_reads(engine,guard=guard):
        with engine.sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as c:
            assert c.execute('PRAGMA cache_size').fetchone()[0]==-65536
            with pytest.raises(sqlite3.OperationalError,match='interrupted'):
                c.execute('SELECT SUM(a.n*b.n) FROM facts a,facts b').fetchone()
    assert calls


def test_order_result_carries_original_deduplicated_child_certificates(tmp_path,monkeypatch):
    m=module();import app.monthly_orders as orders
    child=tmp_path/'day.txt';child.write_text('original',encoding='utf-8')
    proof=fingerprint(child,'monthly_run_child')
    state=tmp_path/'运行状态.sqlite3'
    with sqlite3.connect(state) as c:
        c.execute('CREATE TABLE steps(kind,key,payload,certificates,digest)')
        for kind,key in [('day','one'),('final','result')]:
            payload='{}';certificates=encode([proof])
            digest=__import__('hashlib').sha256(encode([kind,key,payload,certificates]).encode()).hexdigest()
            c.execute('INSERT INTO steps VALUES (?,?,?,?,?)',(kind,key,payload,certificates,digest))
    def calculated(*args,**kwargs):return {'complete':True}
    monkeypatch.setattr(orders,'calculate_month_orders',calculated)
    # 证书保留计算时摘要，不能把后来变化的子文件重新盖章。
    child.write_text('changed later',encoding='utf-8')
    result=m.execute_month_task({'kind':'orders','month':'2026-10','batches':{},'cohort_path':'unused','output_dir':str(tmp_path)})
    assert result['certified_child_files']==[proof]


def test_order_certificate_tampering_is_rejected(tmp_path):
    m=module();state=tmp_path/'运行状态.sqlite3'
    with sqlite3.connect(state) as c:
        c.execute('CREATE TABLE steps(kind,key,payload,certificates,digest)')
        c.execute('INSERT INTO steps VALUES (?,?,?,?,?)',('day','one','{}','[]','wrong-digest'))
    with pytest.raises(ValueError,match='证书'):
        m._order_certificates(tmp_path)


def test_order_conflicting_certificates_cannot_be_silently_deduplicated(tmp_path):
    m=module();state=tmp_path/'运行状态.sqlite3'
    with sqlite3.connect(state) as c:
        c.execute('CREATE TABLE steps(kind,key,payload,certificates,digest)')
        for key,digest_value in [('one','first'),('two','changed')]:
            payload='{}';raw=encode([dict(path=str(tmp_path/'day.txt'),sha256=digest_value,size=1)])
            digest=__import__('hashlib').sha256(encode(['day',key,payload,raw]).encode()).hexdigest()
            c.execute('INSERT INTO steps VALUES (?,?,?,?,?)',('day',key,payload,raw,digest))
    with pytest.raises(ValueError,match='冲突'):
        m._order_certificates(tmp_path)


def test_daily_guard_reports_resumption_after_day_job_finishes(tmp_path,monkeypatch):
    m=module();path=tmp_path/'daily.sqlite3'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE jobs(status)');c.execute("INSERT INTO jobs VALUES ('running')")
    def finish(_seconds):
        with sqlite3.connect(path) as c:c.execute('DELETE FROM jobs')
    monkeypatch.setattr(m.time,'sleep',finish)
    states=[]
    m._guard({'daily_db_path':str(path)},lambda status,message:states.append(status))
    assert states==['waiting','running']


# 认证的旧版 inputs.py 原始字节；测试只解压至临时目录，不读取正式业务库。
_LOCKED_INPUTS_ZLIB = 'eJyNVV1P3EYUfUfiP5iVohknzoqgtqqorD41j1WeKlV0tZpdj1m3/tLMOIEgJFoVQSKSTduEIERFUYUS9QPygNJNKOXHdG2Wp/6F3hnbaxtDG5C8npl775x77rnXjUZj9NcP8er++S8bo8Ovh4PHw8GjuH8Y97eSH/eTt0+SjbWzt2/+Xvmm0WhMTtgs8DSLCCocj2qOFwZMqLUhNyzqCpIZ9QjvuU4nt+E9MvP+B9lZSET57A4sJyeyBaOTE/LforZmO/48ZSFzfIGlj8ECl+qzkxMa/MkNU7qqI73JKA/cuxTrH2kdageMmnK/yQURWE9dLGeecmGmWPLNe47oqWDNIKQ+RqyDdI1wzc7uUTY9x6Vatxf5X82aNlxFLPzh9VvTM++phz6bhW5GoSQDK8ssPrEFZXUsjq3hFCdst7lznxrF0pNstn2uT5lY+Y9txquxyazGiMOp9hlxI/oJYwHDaHR4HPc3k53d8+dHaXmTzbXh8eu4/93Z012obbyxiTIgwFvkCtNyugJLfk35MBS7XLCUXCOlzMyy7NGF9A3DCaAyqxhzaGYd7Dj3lI/Itp2FphvcowzrpomaX/LARyXilVyaPIhYl7ZtKALXxjohVtsjvmMDjsLBo2yeWmblNM2hsIHrU7PSRQUTcyi9jqOWOVdWIJ9DMhBqGfAmSUItXYOKaYDJzyKWnFvV4HAp8RcxAQvFJWpNmZ1ioQIRoyND3XdCXMNi1C7Q9Qv4VQ41LcRP1uM3r8vNDB0+HKyM1o4KCYiI+Vn+RfvdJa4j5dx2/DASHKc/+a1l3WQn6UEn4o5POTelb1NW0OEBpOeB+PO0cpu2tIFUxrr4Dx/uk5D3ApH7AH9ZlBvj4YMtssjNW5c2xXBwnOz9HPcfjo5eABfx6er53vHw5PTs6cvRwV68/v1wsB0/3Eue7ye/yWd8+uvZ6gtUYEuBNOepwCicbnuBD2qAWeFbY+mMt1sFOmgAZkuEGF37/OY1D12K7s50srM+PD5RE1jhyJYXagU4/EBUsHgkDEGnKS+XBk9zHR28ik+eQbrJ+h/Jg5XzlQfJ1k/xq2+TwWr86JnMe2e3Gisbm1fXpGKel1FKWfaH1DIw5RIfGWDJYRjAC4/C0F2EFxZBO6OyiIuRnsWXUW6gdtp2pRFf6WVJhxonDlcjAo8puA2rTwNxO4h8K2XCRksy5nJ5KMoP3u9b8c7Lf/7cXpKBllH1gv/N5WIjAkPdnilHOSWsC9kgPDP9hbU0s6zP3Wy3Psb1d2RkXwjq6bXBoeJd0uwWFbQrYNypj851KAZ0ojCUeXOeBVHIsa7rdUe6EKaOuUbzNGEGqxw16gJ/V/dXPaTs3QzOlJnHn61JMS9ASn2quaXccRnED6qMD7azgzzOcq0NSvO6IpLim1WeUoVQS1YloVX7SNnomlRx5q2kWpdhtSXLwr1wn/4u2kRZN1ZFecWM/he8xZaK'
_LOCKED_INPUTS_SHA = '143fa68de11a47854eb65b3754d4d6691844b3e761693f6ab93c2bd6a4eb81ae'


def locked_inputs(tmp_path):
    import base64, zlib
    target=tmp_path/'monthly_preparation/2026-10/locked_engines'/ _LOCKED_INPUTS_SHA/'inputs.py'
    target.parent.mkdir(parents=True,exist_ok=True)
    raw=zlib.decompress(base64.b64decode(_LOCKED_INPUTS_ZLIB))
    assert __import__('hashlib').sha256(raw).hexdigest()==_LOCKED_INPUTS_SHA
    target.write_bytes(raw)
    manifest=target.parent.parent/'manifest.json'
    manifest.write_text(encode(dict(month='2026-10',inputs=dict(path=str(target),sha256=_LOCKED_INPUTS_SHA,size=2488),reason='测试旧月版本')),encoding='utf-8')
    return manifest,target


def test_locked_month_uses_certified_legacy_validator_and_restores_on_error(tmp_path):
    import sys
    import app.monthly_shortage as engine
    m=module();manifest,target=locked_inputs(tmp_path)
    original=(engine.validate_inputs,engine.fingerprint)
    previous=sys.modules.get('app._locked_month_inputs')
    a=inputs(tmp_path/'in');a['mapping_date']=a['snapshot_date']
    supply=Path(a['supply_path']);renamed=supply.with_name('supply_20261001.xlsx');supply.rename(renamed)
    a.update(supply_path=str(renamed),supply_date='2026-10-01')
    with pytest.raises(RuntimeError,match='中途停止'):
        with m._locked_month_inputs(engine,tmp_path,'2026-10'):
            assert engine.validate_inputs.__module__=='app._locked_month_inputs'
            with pytest.raises(ValueError,match='supply文件日期'):
                engine.validate_inputs(a)
            proof=engine.fingerprint(Path(engine.__file__).with_name('inputs.py'),'engine_source')
            assert proof['sha256']==_LOCKED_INPUTS_SHA and proof['path']==str(target.resolve())
            assert engine.fingerprint(Path(engine.__file__),'engine')['sha256']==original[1](engine.__file__,'engine')['sha256']
            raise RuntimeError('中途停止')
    assert (engine.validate_inputs,engine.fingerprint)==original
    assert sys.modules.get('app._locked_month_inputs') is previous
    # 新日报显式声明业务日货源时可以通过，同一文件仍被归档旧月验证器拒绝。
    from app.inputs import validate_inputs
    assert validate_inputs(a)['supply_date']=='2026-10-01'


@pytest.mark.parametrize('corruption',['bytes','size','month','path'])
def test_locked_month_rejects_invalid_archive_before_swapping_globals(tmp_path,corruption):
    import app.monthly_shortage as engine
    m=module();manifest,target=locked_inputs(tmp_path)
    record=json.loads(manifest.read_text(encoding='utf-8'))
    if corruption=='bytes':target.write_bytes(b'# changed')
    elif corruption=='size':record['inputs']['size']+=1
    elif corruption=='month':record['month']='2026-09'
    elif corruption=='path':record['inputs']['path']=str(target.with_name('other.py'))
    manifest.write_text(encode(record),encoding='utf-8')
    original=(engine.validate_inputs,engine.fingerprint)
    with pytest.raises(ValueError,match='锁定'):
        with m._locked_month_inputs(engine,tmp_path,'2026-10'):
            pytest.fail('损坏归档不得执行引擎')
    assert (engine.validate_inputs,engine.fingerprint)==original


def test_without_manifest_keeps_default_validator(tmp_path):
    import app.monthly_shortage as engine
    original=(engine.validate_inputs,engine.fingerprint)
    with module()._locked_month_inputs(engine,tmp_path,'2026-10'):
        assert (engine.validate_inputs,engine.fingerprint)==original
        a=inputs(tmp_path/'in');a['mapping_date']=a['snapshot_date']
        supply=Path(a['supply_path']);renamed=supply.with_name('supply_20261001.xlsx');supply.rename(renamed);a['supply_path']=str(renamed)
        with pytest.raises(ValueError,match='supply文件日期'):
            engine.validate_inputs(a)


def test_locked_month_daily_facts_keep_archived_dependency_across_current_input_change(tmp_path,monkeypatch):
    import app.monthly_shortage as engine
    import app.remote_sources as remote
    m=module();locked_inputs(tmp_path);package_path,rows=package(tmp_path)
    class Source:
        def __init__(self,*args):pass
        def connect(self):pass
        def acquire(self,obj,progress):
            i=int(obj['key'].removeprefix('supply'))-1
            return Path(rows[i]['supply_path']),{'kind':'test'}
    monkeypatch.setattr(remote,'RemoteSources',Source)
    settings=tmp_path/'automation/settings.json';settings.parent.mkdir();settings.write_text('{}',encoding='utf-8')
    before=(tmp_path/'results.sqlite3').read_bytes()
    first=m.execute_month_task(dict(kind='neutral',day='2026-10-01',data_dir=str(tmp_path)))
    original_fp=engine.fingerprint
    def changed_current_inputs(path,role):
        value=original_fp(path,role)
        if role=='engine_source' and Path(path).name=='inputs.py':value['sha256']='new-daily-code'
        return value
    monkeypatch.setattr(engine,'fingerprint',changed_current_inputs)
    second=m.execute_month_task(dict(kind='neutral',day='2026-10-02',data_dir=str(tmp_path)))
    a,b=engine._read(first['path']),engine._read(second['path'])
    for fact in (a,b):
        dependency=next(x for x in fact['engine_sources'] if Path(x['path']).name=='inputs.py')
        assert dependency['sha256']==_LOCKED_INPUTS_SHA
        assert Path(dependency['path']).is_file()
    assert a['engine_sha256']==b['engine_sha256']
    assert (tmp_path/'results.sqlite3').read_bytes()==before
    assert engine.fingerprint is changed_current_inputs


def test_shortage_summary_also_validates_locked_archive(tmp_path):
    m=module();manifest,target=locked_inputs(tmp_path);target.write_bytes(b'# corrupted')
    with pytest.raises(ValueError,match='锁定'):
        m.execute_month_task(dict(kind='shortage',month='2026-10',data_dir=str(tmp_path),fact_paths=[],cohort_path='unused'))
