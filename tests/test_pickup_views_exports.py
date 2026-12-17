"""揽收默认页面、周期只读投影和异步明细冻结一致性。"""
import json
from datetime import date
from hashlib import sha256
from pathlib import Path

from openpyxl import load_workbook
import pytest

from tests.test_pickup_history import saved
from tests.test_pickup_timeliness import setup
from app.pickup_history import recalculate_saved_result,install_supplement
from app.detail_exports import frozen_results,validate,build_detail
from app.periods import PeriodSummaries


def prepared(tmp_path):
    store,identity,old=saved(tmp_path)
    candidate=recalculate_saved_result(store.path,identity,tmp_path/'candidates')
    install_supplement(store.path.parent,candidate)
    return store,identity,old,candidate


def old_contribution(store,identity,old):
    body=dict(result_id=identity,metric='timeliness',business_date='2026-10-20',observation_date='2026-10-23',
              revision=1,mapping_version='old',rule_version='old-shipping',p0_version=None,result_kind='旧发货',
              mapping_notice='',metrics=old['metrics'],supplier_rows=old['supplier_rows'],owner_rows=old['owner_rows'])
    payload=json.dumps(body,ensure_ascii=False)
    with store.connect() as c:c.execute('INSERT INTO period_daily_contributions VALUES (?,?,?,?,?)',
        ('timeliness','2026-10-20',identity,payload,'old'))
    return payload


def test_period_reads_verified_pickup_instead_of_frozen_shipping_without_update(tmp_path):
    store,identity,old,candidate=prepared(tmp_path)
    periods=PeriodSummaries(store,tmp_path/'periods');payload=old_contribution(store,identity,old)
    rows=periods._read(date(2026,10,20),date(2026,10,20),date(2026,10,23))
    assert rows[0]['metrics'][0]['numerator']==0
    assert rows[0]['timeliness_basis']=='pickup48h'
    assert rows[0]['pickup_candidate_id']==candidate['candidate_id']
    with store.connect() as c:assert c.execute('SELECT payload FROM period_daily_contributions').fetchone()[0]==payload


def test_period_old_shipping_without_new_pickup_is_missing_not_a_rate(tmp_path):
    store,identity,old=saved(tmp_path)
    periods=PeriodSummaries(store,tmp_path/'periods');old_contribution(store,identity,old)
    assert periods._read(date(2026,10,20),date(2026,10,20),date(2026,10,23))==[]


def test_period_refresh_never_registers_unconfirmed_shipping_as_pickup(tmp_path):
    store,identity,old=saved(tmp_path)
    periods=PeriodSummaries(store,tmp_path/'periods')
    assert periods.refresh(today='2026-10-23')['added']==0
    candidate=recalculate_saved_result(store.path,identity,tmp_path/'candidates');install_supplement(store.path.parent,candidate)
    assert periods.refresh(today='2026-10-23')['added']==1
    with store.connect() as c:body=json.loads(c.execute('SELECT payload FROM period_daily_contributions').fetchone()[0])
    assert body['timeliness_basis']=='pickup48h' and body['metrics'][0]['numerator']==0


def export_options(identity=None,**extra):
    from app.presentation import FIRST_DAY
    # 将测试业务日窗口临时放开，业务日仍与源数据完全一致。
    return validate(dict(mode='single',metric='timeliness',start='2026-10-23',end='2026-10-23',
        view='overview',versions={'2026-10-23|timeliness':identity} if identity else {},**extra))


def test_detail_freezes_actual_pickup_even_when_frontend_passes_original_id(tmp_path,monkeypatch):
    import app.detail_exports as module
    monkeypatch.setattr(module,'FIRST_DAY','2026-10-01')
    store,identity,old,candidate=prepared(tmp_path)
    options=export_options(identity);refs=frozen_results(store,options)
    selected=next(r for r in refs if r['metric']=='timeliness')
    assert selected['pickup_snapshot']['candidate_id']==candidate['candidate_id']
    replacement=tmp_path/'replacement';replacement.mkdir()
    inputs=setup(replacement,[{'揽收时间':'2026-10-21'}])
    newer=recalculate_saved_result(store.path,identity,tmp_path/'candidates',orders_path=inputs['orders_path'],
        observation_date='2026-10-23',source_note='同观察日补充版本')
    install_supplement(store.path.parent,newer)
    out=tmp_path/'exports';out.mkdir()
    result=build_detail(store,dict(id='frozen',options=options,results=refs),out,lambda *v:None)
    book=load_workbook(result['file'],read_only=True)
    rows=list(book['准时订单明细'].values);detail=dict(zip(rows[0],rows[1]))
    assert detail['48H揽收判定']=='超时揽收'
    assert '有效揽收' in detail['指标']
    assert candidate['candidate_id'] in str(list(book['来源与版本'].values))
    book.close()


def test_explicit_historical_export_labels_shipping_and_does_not_call_it_pickup(tmp_path,monkeypatch):
    import app.detail_exports as module
    monkeypatch.setattr(module,'FIRST_DAY','2026-10-01')
    store,identity,old,candidate=prepared(tmp_path)
    options=export_options(identity,timeliness_basis='historical');refs=frozen_results(store,options)
    out=tmp_path/'exports';out.mkdir()
    result=build_detail(store,dict(id='history',options=options,results=refs),out,lambda *v:None)
    book=load_workbook(result['file'],read_only=True)
    rows=list(book['准时订单明细'].values);detail=dict(zip(rows[0],rows[1]))
    assert '历史发货口径' in detail['指标']
    assert detail['备注状态']=='准时发货'
    book.close()


def test_detail_frozen_file_tampering_fails_without_publishing(tmp_path,monkeypatch):
    import app.detail_exports as module
    monkeypatch.setattr(module,'FIRST_DAY','2026-10-01')
    store,identity,old,candidate=prepared(tmp_path)
    options=export_options(identity);refs=frozen_results(store,options)
    Path(candidate['data']['details']['timeliness_orders']).write_bytes(b'changed')
    out=tmp_path/'exports';out.mkdir()
    with pytest.raises(ValueError,match='留证文件已变化'):
        build_detail(store,dict(id='tamper',options=options,results=refs),out,lambda *v:None)
    assert not (out/'tamper.xlsx').exists() and not (out/'tamper.partial.xlsx').exists()


def test_direct_owner_export_uses_actual_current_or_historical_basis(tmp_path):
    from app.export import create_export
    store,identity,old,candidate=prepared(tmp_path)
    for result,pickup in [(store.get_result('timeliness','2026-10-20'),True),
                          (store.get_result('timeliness','2026-10-20',identity),False)]:
        path=create_export(result,tmp_path/'exports',scope='srm_daily',daily_section='owner')
        book=load_workbook(path,read_only=True)
        headers=list(book['负责人指标'].values)[0]
        assert ('48H有效揽收率' in headers)==pickup
        assert any('历史发货口径' in str(value) for value in headers)==(not pickup)
        book.close()


def test_presentation_export_records_actual_pickup_rule_and_candidate(tmp_path,monkeypatch):
    import app.presentation as module
    monkeypatch.setattr(module,'FIRST_DAY','2026-10-01')
    store,identity,old,candidate=prepared(tmp_path)
    days=module.presentation_days(store,'2026-10-23','2026-10-23')
    body=days[0]['results']['timeliness']['data']
    assert body['provenance']['pickup_candidate_id']==candidate['candidate_id']
    assert body['metrics'][0]['numerator']==0
    path=module.presentation_export(store,'2026-10-23','2026-10-23',tmp_path/'exports',view='supplier')
    book=load_workbook(path,read_only=True)
    source=list(book['来源与版本'].values);record=dict(zip(source[0],source[1]))
    assert record['规则版本']=='pickup48h-20261118.2'
    assert record['揽收补算版本']==candidate['candidate_id'] and record['时效口径']=='pickup48h'
    assert '48H有效揽收率' in str(list(book['供应商分析'].values)[0])
    book.close()
