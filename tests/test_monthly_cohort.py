from copy import deepcopy
import pytest

def raw(day='2026-11-07'):
    return dict(read_only=True,captured_start=day+'T08:30:00+08:00',captured_end=day+'T08:30:03+08:00',
        suppliers=[dict(supplier_id=1,supplier_no='XNS-1',supplier_name='甲',responsible_person='负责人',cooperation_status=2,deleted=0),dict(supplier_id=2,supplier_no='XNS-2',supplier_name='乙',responsible_person='旧负责人',cooperation_status=4,deleted=0)],
        points=[dict(supply_point_name='店甲',supplier_id=1,status=2,deleted=0),dict(supply_point_name='老店',supplier_id=1,status=4,deleted=1),dict(supply_point_name='退役店',supplier_id=2,status=4,deleted=1)],
        history=[dict(supplier_id=1,supplier_no='XNS-1',supplier_name='旧甲'),dict(supplier_id=1,supplier_no='XNS-1',supplier_name='甲'),dict(supplier_id=2,supplier_no='XNS-2',supplier_name='乙')])

def test_cohort_freezes_actual_seven_day_identity_owner_and_unique_old_aliases(tmp_path):
    from app.monthly_cohort import freeze_cohort,read_cohort
    p=tmp_path/'七日名单.json';r=freeze_cohort('2026-10',raw(),p,purpose='primary',today='2026-11-07')
    assert r['snapshot_date']=='2026-11-07' and len(r['cohort'])==1 and r['cohort'][0]['supplier_no']=='XNS-1'
    assert r['cohort'][0]['owner']=='负责人' and r['aliases']['老店']=='XNS-1' and r['aliases']['退役店']=='XNS-2'
    assert r['score_aliases']['旧甲']=='XNS-1' and read_cohort(p)==r
    assert freeze_cohort('2026-10',raw(),p,purpose='primary',today='2026-11-07')['id']==r['id']
    changed=raw();changed['suppliers'][0]['responsible_person']='新负责人'
    with pytest.raises(ValueError):freeze_cohort('2026-10',changed,p,purpose='primary',today='2026-11-07')

def test_cannot_label_current_or_tenth_day_snapshot_as_seven_day_primary(tmp_path):
    from app.monthly_cohort import freeze_cohort
    with pytest.raises(ValueError):freeze_cohort('2026-10',raw('2026-11-02'),tmp_path/'x.json',purpose='primary',today='2026-11-02')
    with pytest.raises(ValueError):freeze_cohort('2026-10',raw('2026-11-10'),tmp_path/'x.json',purpose='primary',today='2026-11-10')
    r=freeze_cohort('2026-10',raw('2026-11-10'),tmp_path/'ref.json',purpose='comparison',today='2026-11-10')
    assert r['snapshot_date']=='2026-11-10' and r['purpose']=='comparison'

def test_conflicting_active_alias_stops_and_raw_source_mutation_is_detected(tmp_path):
    from app.monthly_cohort import freeze_cohort,read_cohort
    conflict=raw();conflict['suppliers'][1]['cooperation_status']=2;conflict['points'].append(dict(supply_point_name='店甲',supplier_id=2,status=2,deleted=0))
    with pytest.raises(ValueError,match='别名'):freeze_cohort('2026-10',conflict,tmp_path/'bad.json',purpose='primary',today='2026-11-07')
    r=freeze_cohort('2026-10',raw(),tmp_path/'good.json',purpose='primary',today='2026-11-07')
    from pathlib import Path
    Path(r['source']['path']).write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError,match='来源'):read_cohort(tmp_path/'good.json')

def test_acquire_outside_observation_day_never_reads_credentials(tmp_path,monkeypatch):
    from datetime import datetime,timezone,timedelta
    import app.monthly_cohort as m
    monkeypatch.setattr(m,'shanghai_clock',lambda:datetime(2026,11,2,tzinfo=timezone(timedelta(hours=8))))
    with pytest.raises(ValueError,match='观察日'):m.acquire_cohort('2026-10','primary',{},tmp_path/'not-created.json')
    assert not (tmp_path/'not-created.json').exists()

def test_active_orphan_point_cannot_erase_an_existing_active_supplier_alias(tmp_path):
    from app.monthly_cohort import freeze_cohort
    snapshot=raw();snapshot['points'].append(dict(supply_point_name='甲',supplier_id=999,status=2,deleted=0))
    with pytest.raises(ValueError,match='别名'):freeze_cohort('2026-10',snapshot,tmp_path/'bad.json',purpose='primary',today='2026-11-07')


def test_deleted_same_name_is_excluded_only_within_top_priority(tmp_path):
    from app.monthly_cohort import freeze_cohort
    snapshot=raw()
    snapshot['suppliers'][1].update(supplier_name='甲',deleted=1)
    snapshot['points'].append(dict(supply_point_name='店甲',supplier_id=2,status=2,deleted=0))
    r=freeze_cohort('2026-10',snapshot,tmp_path/'same.json',purpose='primary',today='2026-11-07')
    assert r['aliases']['店甲']=='XNS-1'
    assert r['score_aliases']['甲']=='XNS-1'
    assert r['excluded_inactive_aliases']['店甲']==dict(selected='XNS-1',excluded=['XNS-2'],priority=3)


def test_unique_outside_top_priority_does_not_fall_back_to_active_history(tmp_path):
    from app.monthly_cohort import freeze_cohort
    snapshot=raw();snapshot['history'].append(dict(supplier_no='XNS-1',supplier_name='退役店'))
    r=freeze_cohort('2026-10',snapshot,tmp_path/'outside.json',purpose='primary',today='2026-11-07')
    assert r['aliases']['退役店']=='XNS-1'  # 历史名称高于失效供给点
    snapshot['points'][-1].update(status=2,deleted=0)
    r=freeze_cohort('2026-10',snapshot,tmp_path/'outside-high.json',purpose='primary',today='2026-11-07')
    assert r['aliases']['退役店']=='XNS-2'


def test_current_score_company_name_wins_over_history_collision(tmp_path):
    from app.monthly_cohort import freeze_cohort
    snapshot=raw();snapshot['history'].append(dict(supplier_no='XNS-2',supplier_name='甲'))
    r=freeze_cohort('2026-10',snapshot,tmp_path/'scores.json',purpose='primary',today='2026-11-07')
    assert r['score_aliases']['甲']=='XNS-1'
    assert '甲' not in r['score_alias_conflicts']


def test_review_cohort_preserves_actual_capture_date_and_maturity(tmp_path):
    from app.monthly_cohort import freeze_cohort,read_cohort
    r=freeze_cohort('2026-10',raw('2026-11-11'),tmp_path/'review.json',purpose='review',today='2026-11-11')
    assert r['purpose']=='review' and r['snapshot_date']=='2026-11-11'
    assert r['captured_start']=='2026-11-11T08:30:00+08:00'
    assert r['captured_end']=='2026-11-11T08:30:03+08:00'
    assert read_cohort(tmp_path/'review.json')==r
    for month,day in [('2026-10','2026-11-02'),('2026-11','2026-11-11'),('2026-10','2026-11-12')]:
        with pytest.raises(ValueError):
            freeze_cohort(month,raw(day),tmp_path/(day+'.json'),purpose='review',today='2026-11-11')


def test_read_historical_cohort_version_does_not_rewrite(tmp_path):
    from app.monthly_cohort import freeze_cohort,read_cohort
    from app.storage import encode
    from hashlib import sha256
    import json
    path=tmp_path/'old.json';r=freeze_cohort('2026-10',raw(),path,purpose='primary',today='2026-11-07')
    r['version']='monthly-cohort-20261102.1';r.pop('id')
    r['id']=sha256(encode(r).encode()).hexdigest();path.write_text(encode(r),encoding='utf-8')
    before=path.read_bytes()
    assert read_cohort(path)['version']=='monthly-cohort-20261102.1'
    assert path.read_bytes()==before


def test_active_orphan_point_conflict_is_independent_of_source_order(tmp_path):
    from app.monthly_cohort import freeze_cohort
    snapshot=raw()
    snapshot['points'].insert(0,dict(supply_point_name='店甲',supplier_id=999,status=2,deleted=0))
    with pytest.raises(ValueError,match='别名'):
        freeze_cohort('2026-10',snapshot,tmp_path/'orphan-first.json',purpose='primary',today='2026-11-07')


def test_current_active_company_names_cannot_hide_two_current_subjects(tmp_path):
    from app.monthly_cohort import freeze_cohort
    snapshot=raw();snapshot['suppliers'][1].update(supplier_name='甲',cooperation_status=2)
    with pytest.raises(ValueError,match='别名'):
        freeze_cohort('2026-10',snapshot,tmp_path/'two-current.json',purpose='primary',today='2026-11-07')


def test_review_month_becomes_mature_on_next_month_third(tmp_path):
    from app.monthly_cohort import freeze_cohort
    with pytest.raises(ValueError):
        freeze_cohort('2026-10',raw('2026-11-02'),tmp_path/'early.json',purpose='review',today='2026-11-02')
    r=freeze_cohort('2026-10',raw('2026-11-03'),tmp_path/'mature.json',purpose='review',today='2026-11-03')
    assert r['snapshot_date']=='2026-11-03'


def test_acquire_review_reuses_actual_frozen_date_and_rejects_unmature_month(tmp_path,monkeypatch):
    from datetime import datetime,timezone,timedelta
    import app.monthly_cohort as m
    monkeypatch.setattr(m,'shanghai_clock',lambda:datetime(2026,11,11,tzinfo=timezone(timedelta(hours=8))))
    path=tmp_path/'review.json'
    r=m.freeze_cohort('2026-10',raw('2026-11-11'),path,purpose='review',today='2026-11-11')
    before=path.read_bytes()
    assert m.acquire_cohort('2026-10','review',{},path)==r
    assert path.read_bytes()==before
    with pytest.raises(ValueError,match='成熟'):
        m.acquire_cohort('2026-11','review',{},tmp_path/'not-created.json')
    assert not (tmp_path/'not-created.json').exists()
