from pathlib import Path
import json
import sqlite3
from hashlib import sha256

import pytest

from app.storage import ResultStore
from app.timeliness import calculate_timeliness
from tests.test_pickup_timeliness import setup


def saved(tmp_path, *, omit=()):
    inputs = setup(tmp_path, [{'揽收时间':'2026-10-23', '发货时间':'2026-10-21'}], omit=omit)
    data = calculate_timeliness(inputs, tmp_path/'old', assessment=True, assessment_basis='shipping48h')
    store = ResultStore(tmp_path/'formal'/'results.sqlite3')
    mapping = store.save_mapping(data['mapping'])
    identity = store.save_result('timeliness', inputs['business_date'], data, mapping,
                                 data['provenance']['engine_version'], inputs)
    return store, identity, data


def test_default_hides_shipping_rate_and_explicit_version_preserves_original(tmp_path):
    store, identity, original = saved(tmp_path)
    selected = store.get_result('timeliness','2026-10-20')
    assert selected['data']['metrics'] == []
    assert selected['data']['provenance']['pickup_status'] == '待重算'
    assert selected['data']['details'] == {}
    assert selected['id'] == identity
    historical = store.get_result('timeliness','2026-10-20',identity)
    assert historical['data']['metrics'] == original['metrics']
    assert historical['data']['provenance']['timeliness_basis'] == 'shipping48h'


def test_backfill_is_independent_and_selection_checks_saved_source(tmp_path):
    from app.pickup_history import recalculate_saved_result, install_supplement
    store, identity, original = saved(tmp_path)
    before = sha256(store.path.read_bytes()).hexdigest()
    p0_version = store.save_p0('2026-10',['123'],'p0-proof')
    before = sha256(store.path.read_bytes()).hexdigest()
    candidate = recalculate_saved_result(store.path, identity, tmp_path/'candidates')
    assert candidate['status'] == '已重算'
    assert candidate['data']['metrics'][0]['numerator'] == 0
    assert candidate['data']['provenance']['p0_version'] == p0_version
    assert candidate['data']['provenance']['timeliness_basis'] == 'pickup48h'
    assert candidate['data']['provenance']['pickup_supplement_of'] == identity
    assert sha256(store.path.read_bytes()).hexdigest() == before
    install_supplement(store.path.parent, candidate)
    projected = store.get_result('timeliness','2026-10-20')
    assert projected['id'] == identity and projected['revision'] == 1
    assert projected['data']['metrics'][0]['numerator'] == 0
    assert projected['data']['provenance']['pickup_status'] == '已重算'
    assert store.get_result('timeliness','2026-10-20',identity)['data']['metrics'] == original['metrics']
    assert sha256(store.path.read_bytes()).hexdigest() == before
    repeated = recalculate_saved_result(store.path, identity, tmp_path/'candidates')
    assert repeated['candidate_id'] == candidate['candidate_id']


def test_missing_pickup_source_is_pending_and_never_reuses_shipping_facts(tmp_path):
    from app.pickup_history import recalculate_saved_result
    store, identity, _ = saved(tmp_path, omit=['揽收时间'])
    candidate = recalculate_saved_result(store.path, identity, tmp_path/'candidates')
    assert candidate['status'] == '待补源'
    assert '揽收时间' in candidate['reason']
    assert 'data' not in candidate


def test_changed_original_source_blocks_backfill(tmp_path):
    from app.pickup_history import recalculate_saved_result
    store, identity, original = saved(tmp_path)
    Path(next(f['path'] for f in original['provenance']['files'] if f['role']=='orders')).write_bytes(b'changed')
    with pytest.raises(ValueError,match='来源指纹'):
        recalculate_saved_result(store.path, identity, tmp_path/'candidates')


def test_changed_candidate_detail_is_not_displayed(tmp_path):
    from app.pickup_history import recalculate_saved_result, install_supplement
    store, identity, _ = saved(tmp_path)
    candidate = recalculate_saved_result(store.path, identity, tmp_path/'candidates')
    install_supplement(store.path.parent, candidate)
    Path(candidate['data']['details']['timeliness_orders']).write_bytes(b'changed')
    selected = store.get_result('timeliness','2026-10-20')
    assert selected['data']['metrics'] == []
    assert selected['data']['provenance']['pickup_status'] == '待重算'


def test_lan_hides_historical_shipping_and_uses_independent_pickup(tmp_path):
    from app.pickup_history import recalculate_saved_result, install_supplement
    from app.lan_snapshot import build_snapshot
    store, identity, _ = saved(tmp_path)
    snapshot = build_snapshot(store.path, tmp_path/'missing.json', today='2026-10-23')
    assert snapshot['metrics']['timeliness']['status'] == 'pending_recalculation'
    assert snapshot['metrics']['timeliness']['overall'] is None
    assert snapshot['days'][0]['metrics'] == []
    candidate = recalculate_saved_result(store.path, identity, tmp_path/'candidates')
    install_supplement(store.path.parent, candidate)
    snapshot = build_snapshot(store.path, tmp_path/'missing.json', today='2026-10-23')
    assert snapshot['metrics']['timeliness']['overall']['numerator'] == 0
    assert snapshot['metrics']['timeliness']['timeliness_basis'] == 'pickup48h'
    assert snapshot['days'][0]['result_id'] == identity


def test_inspection_counts_real_manifest_sources_instead_of_small_manifest(tmp_path):
    from tools.recalculate_pickup_history import inspect_rows
    from app.source_files import write_merged_manifest
    from app.inputs import fingerprint
    inputs=setup(tmp_path,[{'揽收时间':'2026-10-21'}])
    manifest=write_merged_manifest(inputs['orders_path'],inputs['orders_path'],tmp_path/'manifest.json',['渠道订单编号','mtSku'])
    item=dict(id='old',business_date='2026-10-20',inputs=json.dumps({'orders_path':str(manifest)}),data=json.dumps({'provenance':{'elapsed_seconds':100}}))
    report=inspect_rows([item])
    assert report['estimated_source_scan_bytes']==Path(inputs['orders_path']).stat().st_size*2
    assert report['previous_elapsed_seconds_total']==100


def test_old_pickup_rule_without_partial_refund_fix_is_not_confirmed(tmp_path):
    from app.pickup_history import apply_pickup_supplement
    data={'metrics':[{'rate':1}], 'provenance':{'timeliness_basis':'pickup48h','engine_version':'timeliness-pickup48h-20261118.1'}}
    selected=apply_pickup_supplement(data,tmp_path,'old')
    assert selected['metrics']==[]
    assert selected['provenance']['pickup_status']=='待重算'


def test_new_pickup_result_passes_through_without_requiring_supplement(tmp_path):
    from app.pickup_history import apply_pickup_supplement
    inputs=setup(tmp_path,[{'揽收时间':'2026-10-21'}])
    data=calculate_timeliness(inputs,tmp_path/'out')
    assert apply_pickup_supplement(data,tmp_path,'new')==data


def test_cli_run_select_is_repeatable_and_reports_pending_source(tmp_path):
    from tools.recalculate_pickup_history import main
    store,identity,_=saved(tmp_path,omit=['揽收时间'])
    report=main(['--database',str(store.path),'--result-id',identity,'--output',str(tmp_path/'candidates'),'--run','--select'])
    assert report[0]['status']=='待补源' and not report[0]['selected']
    assert not (store.path.parent/'pickup_supplements'/(identity+'.json')).exists()


def test_replacement_source_requires_actual_observation_and_preserves_original(tmp_path):
    from app.pickup_history import recalculate_saved_result
    store,identity,_=saved(tmp_path,omit=['揽收时间'])
    replacement=tmp_path/'replacement';replacement.mkdir()
    inputs=setup(replacement,[{'揽收时间':'2026-10-24'}])
    with pytest.raises(ValueError,match='观察日期和来源说明'):
        recalculate_saved_result(store.path,identity,tmp_path/'candidates',orders_path=inputs['orders_path'])
    candidate=recalculate_saved_result(store.path,identity,tmp_path/'candidates',orders_path=inputs['orders_path'],
        observation_date='2026-10-25',source_note='补源实际观察日期为25日')
    assert candidate['data']['provenance']['observation_date']=='2026-10-25'
    assert candidate['data']['provenance']['source_note']=='补源实际观察日期为25日'
    assert candidate['data']['metrics'][0]['numerator']==0
    assert store.get_result('timeliness','2026-10-20',identity)['data']['metrics'][0]['numerator']==1


def test_candidate_manifest_tampering_is_not_displayed(tmp_path):
    from app.pickup_history import recalculate_saved_result,install_supplement
    store,identity,_=saved(tmp_path)
    candidate=recalculate_saved_result(store.path,identity,tmp_path/'candidates')
    install_supplement(store.path.parent,candidate)
    path=Path(candidate['candidate_path'])
    tampered=json.loads(path.read_text(encoding='utf-8'));tampered['data']['metrics'][0]['numerator']=999
    path.write_text(json.dumps(tampered),encoding='utf-8')
    assert store.get_result('timeliness','2026-10-20')['data']['metrics']==[]


def test_cli_parallel_mode_preserves_pending_results_and_no_selection(tmp_path):
    from tools.recalculate_pickup_history import main
    store,identity,_=saved(tmp_path,omit=['揽收时间'])
    report=main(['--database',str(store.path),'--result-id',identity,'--output',str(tmp_path/'parallel'),
                 '--run','--select','--workers','2','--newest-first'])
    assert report[0]['status']=='待补源' and not report[0]['selected']
