import json
from copy import deepcopy
from datetime import datetime, timezone

import pytest
from openpyxl import load_workbook

from app.storage import ResultStore


def directory(tmp_path, owner='最新商管'):
    body = dict(schema='srm-current-suppliers-v1', queried_at=datetime.now(timezone.utc).isoformat(), suppliers=[
        dict(supplier_no='A', supplier_id=1, supplier_name='合作主体', responsible_person=owner, cooperation_status=2, deleted=0, active_point_count=1),
        dict(supplier_no='B', supplier_id=2, supplier_name='淘汰主体', responsible_person='旧商管', cooperation_status=4, deleted=0),
        dict(supplier_no='C', supplier_id=3, supplier_name='删除主体', responsible_person='旧商管', cooperation_status=2, deleted=1),
    ])
    path=tmp_path/'supplier_score/current_directory.json';path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(body,ensure_ascii=False),encoding='utf-8')
    return path


def saved(tmp_path):
    store=ResultStore(tmp_path/'results.sqlite3')
    members=[dict(identity='partner',supplier=name,supplier_no=no,supplier_id=i,owner='原商管',p0=False,numerator=1,denominator=10,rate=.1) for i,no,name in [(1,'A','合作主体'),(2,'B','淘汰主体'),(3,'C','删除主体')]]
    mapping=store.save_mapping({'suppliers':{r['supplier']:dict(r,code=r['supplier']) for r in members}})
    identity=store.save_result('shortage','2026-11-17',dict(metrics=[dict(key='partner',numerator=3,denominator=30,rate=.1)],supplier_rows=members,owner_rows=[dict(identity='partner',owner='原商管',p0=False,numerator=3,denominator=30,rate=.1)],details={},provenance={'observation_date':'2026-11-18'}),mapping,'r1',{})
    return store,identity


def test_current_cooperation_controls_visibility_and_owner_changes_do_not_rewrite_history(tmp_path):
    from app.presentation import presentation_days
    store,identity=saved(tmp_path);directory(tmp_path)
    before=deepcopy(store.get_result('shortage','2026-11-17',identity))
    result=presentation_days(store,'2026-11-18','2026-11-18')[0]['results']['shortage']['data']
    assert [r['supplier_no'] for r in result['supplier_rows']]==['A']
    assert result['supplier_rows'][0]['owner']=='最新商管'
    assert result['supplier_rows'][0]['saved_owner']=='原商管'
    assert result['metrics'][0]['numerator']==3
    assert result['owner_rows'][0]['owner']=='原商管'
    assert store.get_result('shortage','2026-11-17',identity)==before
    directory(tmp_path,'次日商管')
    assert presentation_days(store,'2026-11-18','2026-11-18')[0]['results']['shortage']['data']['supplier_rows'][0]['owner']=='次日商管'


def test_intranet_and_supplier_excel_use_the_same_current_scope(tmp_path):
    from app.lan_snapshot import build_snapshot
    from app.presentation import presentation_export
    store,_=saved(tmp_path);directory(tmp_path)
    settings=tmp_path/'settings.json';settings.write_text('{}')
    snapshot=build_snapshot(store.path,settings,today='2026-11-18')
    assert [(r['supplier_no'],r['owner']) for r in snapshot['suppliers']]==[('A','最新商管')]
    path=presentation_export(store,'2026-11-18','2026-11-18',tmp_path/'exports',view='supplier',owner='最新商管')
    rows=list(load_workbook(path,read_only=True).worksheets[0].values)
    assert len(rows)==2 and rows[1][:3]==('合作主体','A','最新商管')


def test_score_projection_and_input_roster_use_current_status_without_modifying_catalogue(tmp_path):
    from app.server import create_app
    from app.supplier_score import build_score_snapshot,catalogue
    from fastapi.testclient import TestClient
    store,_=saved(tmp_path);directory(tmp_path)
    result=build_score_snapshot(store.path,today='2026-11-20',robot_path=tmp_path/'missing.sqlite')
    assert [(r['supplier_no'],r['owner']) for r in result['suppliers']]==[('A','最新商管')]
    with store.connect() as c:roster,_=catalogue(c)
    assert set(roster)=={'A','B','C'}
    app=create_app(tmp_path);client=TestClient(app,base_url='http://localhost',headers={'X-Dashboard-Token':app.state.token})
    rows=client.get('/api/score/suppliers').json()
    assert [(r['supplier_no'],r['owner']) for r in rows]==[('A','最新商管')]


def test_failed_refresh_keeps_last_success_and_next_refresh_updates_owner(tmp_path):
    from app.supplier_directory import SupplierDirectorySync,load_directory
    directory(tmp_path)
    initial=(tmp_path/'supplier_score/current_directory.json').read_bytes()
    def fail(config,folder):raise ConnectionError('连接失败')
    sync=SupplierDirectorySync(tmp_path,lambda:{},fetcher=fail)
    assert sync.once() is False
    assert (tmp_path/'supplier_score/current_directory.json').read_bytes()==initial
    value=json.loads(initial);value['suppliers'][0]['responsible_person']='次日商管'
    sync.fetcher=lambda config,folder:value
    assert sync.once() is True
    assert load_directory(tmp_path).members()[0]['owner']=='次日商管'
    assert sync.status()['error'] is None


def test_missing_id_does_not_match_another_subject_by_name(tmp_path):
    from app.supplier_directory import load_directory
    directory(tmp_path);scope=load_directory(tmp_path)
    assert scope.project([dict(supplier_no='Z',supplier='合作主体',owner='错配')])==[]
    assert scope.project([dict(supplier_id=2,supplier='合作主体',owner='错配')])==[]


def test_directory_thread_starts_before_settings_and_syncs_after_settings_appears(tmp_path):
    from app.supplier_directory import SupplierDirectorySync
    import time
    calls=[]
    sync=SupplierDirectorySync(tmp_path,lambda:{},fetcher=lambda config,folder: (calls.append(1) or json.loads((tmp_path/'payload.json').read_text(encoding='utf-8'))),interval=0.01)
    sync.start();time.sleep(.03);assert calls==[]
    (tmp_path/'automation').mkdir();(tmp_path/'automation/settings.json').write_text('{}',encoding='utf-8')
    (tmp_path/'payload.json').write_text(json.dumps(dict(schema='srm-current-suppliers-v1',queried_at=datetime.now(timezone.utc).isoformat(),suppliers=[dict(supplier_no='A',supplier_id=1,supplier_name='甲',responsible_person='乙',cooperation_status=2,deleted=0,active_point_count=1)])),encoding='utf-8')
    for _ in range(30):
        if calls:break
        time.sleep(.01)
    sync.close();assert calls


def test_invalid_directory_does_not_replace_last_success(tmp_path):
    from app.supplier_directory import SupplierDirectorySync,load_directory
    good=directory(tmp_path)
    old=good.read_bytes()
    bad=dict(json.loads(old));bad['suppliers'][0]['supplier_name']=''
    sync=SupplierDirectorySync(tmp_path,lambda:{},fetcher=lambda config,folder:bad)
    assert sync.once() is False
    assert good.read_bytes()==old


def test_supplier_detail_export_freezes_current_selection_and_retains_saved_owner(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from app.detail_exports import DetailExportManager,build_detail
    store,_=saved(tmp_path);directory(tmp_path)
    detail=tmp_path/'orders.parquet'
    rows=[dict(identity='partner',supplier=name,supplier_no=no,supplier_id=i,owner='原商管',p0=False,sku=no,channel='1688') for i,no,name in [(1,'A','合作主体'),(2,'B','淘汰主体')]]
    pq.write_table(pa.Table.from_pylist(rows),detail)
    mapping=store.save_mapping({})
    store.save_result('procurement','2026-11-17',dict(metrics=[],supplier_rows=rows,details={'procurement':str(detail)},provenance={'observation_date':'2026-11-18'}),mapping,'r1',{})
    manager=DetailExportManager(store,tmp_path/'detail_exports')
    job=manager.submit(dict(start='2026-11-18',end='2026-11-18',metric='procurement',view='supplier',owner='最新商管'))
    directory(tmp_path,'之后变更的商管')
    output=build_detail(store,job,manager.folder,lambda *args:None)
    book=load_workbook(output['file'],read_only=True)
    values=list(book['采购明细'].values);headers=values[0]
    assert len(values)==2
    assert values[1][headers.index('商管负责人（SRM当前）')]=='最新商管'
    assert values[1][headers.index('原保存负责人')]=='原商管'


def test_intranet_hides_subject_with_no_cooperating_shop(tmp_path):
    from app.lan_snapshot import build_snapshot
    store, _ = saved(tmp_path)
    path = directory(tmp_path)
    roster = json.loads(path.read_text(encoding='utf-8'))
    roster['suppliers'][0]['active_point_count'] = 0
    path.write_text(json.dumps(roster), encoding='utf-8')
    settings = tmp_path / 'settings.json'
    settings.write_text('{}')
    snapshot = build_snapshot(store.path, settings, today='2026-11-20')
    assert snapshot['suppliers'] == []
    assert snapshot['supplier_assessment']['suppliers'] == []
