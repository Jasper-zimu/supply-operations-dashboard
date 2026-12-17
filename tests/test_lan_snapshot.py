"""内网快照只能读取已保存结果，输出严格白名单。"""
import importlib.util
import json
import sqlite3
from hashlib import sha256
from datetime import datetime, timezone

import pytest


def api():
    assert importlib.util.find_spec('app.lan_snapshot'), '需要实现只读快照模块'
    from app import lan_snapshot
    return lan_snapshot


@pytest.fixture
def source(tmp_path):
    db = tmp_path / 'results.sqlite3'
    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps(dict(enabled=True, start_time='08:30', retry_minutes=15,
                                         rules_path='D:/secret', token='SECRET')), encoding='utf-8')
    with sqlite3.connect(db) as c:
        c.executescript('''CREATE TABLE results(id TEXT, metric TEXT, business_date TEXT,
            revision INTEGER, data TEXT, rule_version TEXT);
            CREATE TABLE automation_runs(dashboard_date TEXT,metric TEXT,payload TEXT,updated_at TEXT);''')
        data = dict(metrics=[dict(key='total', numerator=0, denominator=10, rate=0,
                                 p0=False, token='SECRET'),
                             dict(key='partner', numerator=0, denominator=0, rate=None),
                             dict(key='partner_p0', numerator=0, denominator=2, rate=0, p0=True),
                             dict(key='category:partner:private',numerator=1,denominator=2,rate=.5),
                             dict(key='link',numerator=1,denominator=2,rate=.5)],
                    supplier_rows=[dict(identity='partner', supplier='甲', supplier_no='001',
                                        owner='乙', p0=False, numerator=0, denominator=10, rate=0,
                                        raw_json='SECRET'),
                                   dict(identity='link', supplier='不发布', rate=1)],
                    provenance=dict(engine_version='engine-v1', p0_status='已提供',
                                    files=[dict(path='D:/SECRET')]), details={'path': 'D:/SECRET'})
        c.execute('INSERT INTO results VALUES (?,?,?,?,?,?)',
                  ('original','shortage','2026-11-10',1,json.dumps(data),'v1'))
        data['metrics'][0]['numerator'] = 9
        c.execute('INSERT INTO results VALUES (?,?,?,?,?,?)',
                  ('corrected','shortage','2026-11-10',2,json.dumps(data),'v2'))
        c.execute('INSERT INTO automation_runs VALUES (?,?,?,?)',
                  ('2026-11-11','shortage',json.dumps(dict(status='waiting',progress='D:/SECRET',
                                                        error='TOKEN')), 'now'))
    return db, settings


def test_original_revision_zero_missing_dates_and_partner_only(source):
    db, settings = source
    before = sha256(db.read_bytes()).hexdigest()
    s = api().build_snapshot(db, settings, today='2026-11-12')
    assert s['schema'] == 'supply-lan-v1'
    assert s['result_count'] == 1
    m = s['metrics']['shortage']
    assert (m['latest_date'],m['expected_date'],m['status']) == ('2026-11-10','2026-11-11','behind')
    assert (m['result_id'],m['revision'],m['engine_version']) == ('original',1,'engine-v1')
    assert (m['overall']['numerator'],m['overall']['denominator'],m['overall']['rate']) == (0,10,0)
    assert m['partner']['rate'] is None
    assert s['metrics']['refund']['expected_date'] == '2026-10-13'
    assert s['metrics']['refund']['status'] == 'missing'
    assert s['metrics']['refund']['overall'] is None
    assert any(r['key']=='partner_p0' for r in s['days'][0]['metrics'])
    assert {r['key'] for r in s['days'][0]['metrics']} == {'total','partner','partner_p0','link'}
    assert s['suppliers'] == [dict(date='2026-11-10',dashboard_date='2026-11-11',metric='shortage',supplier_no='001',
                                  supplier='甲',owner='乙',p0=False,numerator=0,denominator=10,rate=0,amount=None)]
    assert sha256(db.read_bytes()).hexdigest() == before
    text = json.dumps(s)
    assert 'SECRET' not in text and 'raw_json' not in text and 'files' not in text


def test_automation_drops_paths_and_unknown_status(source):
    db, settings = source
    with sqlite3.connect(db) as c:
        c.execute('INSERT INTO automation_runs VALUES (?,?,?,?)',
                  ('2026-11-12','refund',json.dumps(dict(status='D:/SECRET')), 'now'))
    s = api().get_automation_status(db, settings)
    assert set(s) == {'enabled','start_time','retry_minutes','runs'}
    assert s['enabled'] is True
    assert s['runs'] == [dict(dashboard_date='2026-11-12',metric='refund',status='unknown'),
                         dict(dashboard_date='2026-11-11',metric='shortage',status='waiting')]
    assert 'SECRET' not in json.dumps(s)


def test_lan_uses_only_explicitly_selected_procurement_correction(source):
    db, settings = source
    correction = 'a' * 32
    with sqlite3.connect(db) as c:
        for number, (identity, amount) in enumerate(
                [('base', '167824.99'), (correction, '837294.45'), ('later', '900000.00')], 1):
            result = dict(metrics=[dict(key='local', amount=amount)],
                          provenance=dict(observation_date='2026-11-20'))
            c.execute('INSERT INTO results VALUES (?,?,?,?,?,?)',
                      (identity, 'procurement', '2026-11-19', number, json.dumps(result), 'v1'))
    snapshot = api().build_snapshot(db, settings, today='2026-11-20',
                                    procurement_corrections={'2026-11-19': correction})
    point = next(row for row in snapshot['days'] if row['metric'] == 'procurement')
    assert (point['revision'], point['result_id'], point['metrics'][0]['amount']) == (2, correction, '837294.45')
    assert snapshot['metrics']['shortage']['revision'] == 1
    with pytest.raises(ValueError, match='采购更正'):
        api().build_snapshot(db, settings, today='2026-11-20',
                             procurement_corrections={'2026-11-18': correction})


def test_monthly_reference_explicit_mapping_and_nested_whitelist(source, tmp_path):
    db, settings = source
    data = tmp_path/'private.json'
    data.write_text(json.dumps(dict(timeliness_basis='shipping48h',purpose='review',
        source_observation='2026-11-03',summary=[dict(supplier_no='001',supplier='甲',owner='乙',
        procurement='100.00',refund_rate=None,feedback_scores=[5,0,None],manual_fine=0,redline_fine=0,
        fines=dict(shortage='1.00',timeliness='2.00',refund='3.00',feedback='4.00',total='10.00',
                   private_path='D:/SECRET'),raw_json='SECRET')],
        detail_csv='D:/SECRET')), encoding='utf-8')
    ref = dict(data_path=str(data),workbook_path='D:/SECRET.xlsx',month='2026-10',
               cohort_date='2026-11-07',label='十月48H罚款参考')
    a = api().build_snapshot(db,settings,ref,today='2026-11-12')['assessment']
    assert a['month']=='2026-10' and a['purpose']=='十月罚款参考金额'
    assert a['order_observation']=='2026-11-03' and a['supplier_count']==1
    assert a['total_fines']=='10.00'
    assert set(a['rows'][0]['fines']) == {'shortage','timeliness','refund','feedback','total'}
    assert a['rows'][0]['manual_fine']==0 and a['rows'][0]['refund_rate'] is None
    assert 'SECRET' not in json.dumps(a) and '独立月重算' in api().build_snapshot(db,settings,ref)['notice']


def test_missing_database_is_never_created(tmp_path):
    db = tmp_path/'missing'/'results.sqlite3'
    with pytest.raises(sqlite3.OperationalError):
        api().build_snapshot(db,tmp_path/'settings.json')
    assert not db.exists() and not db.parent.exists()


def test_connection_is_readonly_query_only_and_transactional(source):
    db, _ = source
    with api()._read_connection(db) as c:
        assert c.in_transaction and c.execute('PRAGMA query_only').fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            c.execute('DELETE FROM results')


def test_no_settings_or_automation_table_is_supported(source):
    db, settings = source
    settings.unlink()
    with sqlite3.connect(db) as c:
        c.execute('DROP TABLE automation_runs')
    s=api().build_snapshot(db,settings,today='2026-11-11')
    assert s['metrics']['shortage']['status']=='current'
    assert s['automation']==dict(enabled=False,start_time='08:30',retry_minutes=15,runs=[])


def test_actual_monthly_purpose_is_mapped_without_exposing_source_text(source, tmp_path):
    db, settings = source
    data=tmp_path/'month.json'
    data.write_text(json.dumps(dict(purpose='十月罚款参考金额',timeliness_basis='shipping48h',
        summary=[dict(fines={'total': None})])),encoding='utf-8')
    s=api().build_snapshot(db,settings,dict(data_path=data,month='2026-10'))
    assert s['assessment']['purpose']=='十月罚款参考金额'
    assert s['assessment']['total_fines'] is None


def test_job_status_is_used_without_progress_or_error(source):
    db, settings = source
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE jobs(id TEXT,status TEXT,error TEXT)')
        c.execute('INSERT INTO jobs VALUES (?,?,?)',('a','succeeded','D:/SECRET'))
        c.execute('UPDATE automation_runs SET payload=?',
                  (json.dumps(dict(status='queued',job_id='a')),))
    assert api().get_automation_status(db,settings)['runs'][0]['status']=='succeeded'


def test_default_today_uses_shanghai_date_and_preserves_money_zero(source, monkeypatch):
    db, settings=source
    from app.automation import shanghai_clock
    module=api()
    monkeypatch.setattr(module,'shanghai_clock',lambda: shanghai_clock(datetime(2026,11,11,17,tzinfo=timezone.utc)))
    with sqlite3.connect(db) as c:
        c.execute('INSERT INTO results VALUES (?,?,?,?,?,?)',('money','procurement','2026-11-11',1,
            json.dumps(dict(metrics=[dict(key='procurement',amount='0.00',rate=None,unit='money')])),'v1'))
    m=module.build_snapshot(db,settings)['metrics']['procurement']
    assert m['expected_date']=='2026-11-11' and m['status']=='current'
    assert m['overall']['amount']=='0.00' and m['overall']['rate'] is None


def test_nested_non_numeric_payloads_and_local_paths_never_reach_output(source, tmp_path):
    db, settings=source
    data=tmp_path/'month.json'
    data.write_text(json.dumps(dict(purpose='review',timeliness_basis='shipping48h',summary=[dict(
        supplier='\\private\\SECRET',feedback_scores=[{'token':'SECRET'},'D:/SECRET'],
        procurement={'path':'SECRET'},fines={'total':{'token':'SECRET'}})])),encoding='utf-8')
    s=api().build_snapshot(db,settings,dict(data_path=data,month='2026-10'))
    assert 'SECRET' not in json.dumps(s)
    assert s['assessment']['rows'][0]['feedback_scores']==[None,None]


@pytest.mark.parametrize('source_status,expected_status', [('待清单','待清单'),('D:/SECRET','未知')])
def test_p0_pending_list_preserves_nulls_and_unknown_status_stays_filtered(source, source_status, expected_status):
    db, settings=source
    with sqlite3.connect(db) as c:
        data=json.loads(c.execute('SELECT data FROM results WHERE id=?',('original',)).fetchone()[0])
        data['provenance']['p0_status']=source_status
        p0=next(r for r in data['metrics'] if r['key']=='partner_p0')
        p0.update(numerator=None,denominator=None,rate=None)
        c.execute('UPDATE results SET data=? WHERE id=?',(json.dumps(data),'original'))
    s=api().build_snapshot(db,settings,today='2026-11-12')
    assert s['metrics']['shortage']['p0_status']==expected_status
    p0=next(r for r in s['days'][0]['metrics'] if r['key']=='partner_p0')
    assert (p0['numerator'],p0['denominator'],p0['rate'])==(None,None,None)
    assert 'SECRET' not in json.dumps(s)
