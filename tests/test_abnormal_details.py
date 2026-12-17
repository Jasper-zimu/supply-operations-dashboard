from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from pathlib import Path
import csv

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.abnormal_details import install_abnormal_details, collect_rows
from app.score_facts import refresh_local_facts
from app.score_monthly import VERSION as MONTH_VERSION, public_results
from app.storage import ResultStore, encode


def write(path, rows):
    pq.write_table(pa.Table.from_pylist(rows), path)
    return str(path)


def test_saved_empty_refund_and_procurement_files_preserve_known_zero(tmp_path):
    refund = tmp_path / 'refund.parquet'
    pq.write_table(pa.table({'business_date': pa.array([], type=pa.string())}), refund)
    assert collect_rows({'refund_orders': str(refund)}, 'refund', 'daily', 'XNS123', saved_summary=[]) == ([], Decimal(0))
    with pytest.raises(ValueError, match='分子分母不一致'):
        collect_rows({'refund_orders': str(refund)}, 'refund', 'daily', 'XNS123', saved_summary=[
            {'supplier_no': 'XNS123', 'identity': 'partner', 'numerator': 5, 'denominator': 10},
        ])
    procurement = tmp_path / 'procurement.parquet'
    fields = 'business_date supplier owner identity supplier_no p0 amount original_amount successful_refund included'.split()
    pq.write_table(pa.table({field: pa.array([], type=pa.bool_() if field in ('p0', 'included') else pa.string())
                             for field in fields}), procurement)
    assert collect_rows({'procurement_exceptions': str(procurement)}, 'procurement', 'daily', 'XNS123') == ([], Decimal(0))
    with pytest.raises(ValueError, match='缺少供应商筛选'):
        collect_rows({'procurement_exceptions': str(refund)}, 'procurement', 'daily', 'XNS123')


def shortage_fixture(tmp_path, business_date='2026-11-18'):
    store = ResultStore(tmp_path / 'results.sqlite3')
    mapping = store.save_mapping({})
    no = 'XNS123'
    common = {'supplier': '商颜代号', 'supplier_no': no, 'identity': 'partner',
              '供应来源': '1688', 'p0': False, '联系人手机号': '13300000000'}
    rows = [dict(common, 牵牛花sku='000012345678901234567', 计划状态说明='库存不足', 二级分类='库存不足'),
            dict(common, 牵牛花sku='9', 计划状态说明='强凑过高', 二级分类='强凑过高'),
            dict(common, 牵牛花sku='8', 计划状态说明='店铺关闭', 二级分类='店铺关闭'),
            dict(common, supplier_no='XNS1234', 牵牛花sku='999', 计划状态说明='库存不足', 二级分类='库存不足')]
    details = {'web_shortage': write(tmp_path / 'web.parquet', rows),
               'batch_shortage': write(tmp_path / 'batch.parquet', [dict(common, 牵牛花sku='000012345678901234567', 计划状态说明='小于最小起批量', 二级分类='起批量不为1')]),
               'web_supply': write(tmp_path / 'supply.parquet', [dict(common, 牵牛花sku=r['牵牛花sku']) for r in rows[:3]])}
    body = dict(business_date=business_date, supplier_rows=[dict(common, numerator=3, denominator=3)], details=details)
    identity = store.save_result('shortage', business_date, body, mapping, 'test', {})
    return store, identity, details


def test_score_and_daily_detail_distinguish_their_source_rules(tmp_path, monkeypatch):
    monkeypatch.setattr('app.abnormal_details.shanghai_clock', lambda: datetime(2026, 11, 21))
    store, identity, details = shortage_fixture(tmp_path, '2026-11-19')
    refresh_local_facts(store, date(2026, 11, 20))
    app = FastAPI()
    install_abnormal_details(app, tmp_path)
    client = TestClient(app)
    opts = dict(supplier='商颜代号', metric='shortage', start='2026-11-20', end='2026-11-21', scope='score')
    result = client.get('/api/abnormal-details', params=opts).json()
    assert result['total'] == 1
    assert [s['status'] for s in result['sources']] == ['ready', 'pending']
    assert result['rows'][0][:4] == ['2026-11-20', '2026-11-19', 'XNS123', '000012345678901234567']
    assert result['rows'][0][4] == '库存不足'
    assert identity in result['rows'][0]
    assert '13300000000' not in str(result)
    response = client.get('/api/abnormal-details', params=dict(opts, format='csv', stamp=result['stamp']))
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/csv')
    csv_rows = list(csv.reader(StringIO(response.content.decode('utf-8-sig'))))
    assert "'000012345678901234567" in csv_rows[1]
    assert '待处理' in response.text
    saved = Path(details['web_shortage'])
    saved.write_bytes(saved.read_bytes()+b'changed')
    assert client.get('/api/abnormal-details', params=dict(opts, stamp=result['stamp'])).status_code == 409


def test_actual_daily_numerator_is_deduplicated_and_supplier_bound(tmp_path):
    store, _, _ = shortage_fixture(tmp_path)
    app = FastAPI()
    install_abnormal_details(app, tmp_path)
    opts = dict(supplier='XNS123', metric='shortage', start='2026-11-19', end='2026-11-19', scope='daily')
    result = TestClient(app).get('/api/abnormal-details', params=opts).json()
    assert {r[3] for r in result['rows']} == {'000012345678901234567', '9', '8'}


def test_refund_uses_eligible_selected_merchant_amount_and_no_private_fields(tmp_path):
    common = dict(supplier_no='XNS1', identity='partner', mtSku='1', 采购渠道='1688', 渠道订单编号='=BAD', keyword='少货', earliest_success_initiated_at='2026-11-01T12:00:00', merchant='5.05', selected=True, valid_denominator=True, 买家手机号='13300000000')
    paths = {'refund_orders': write(tmp_path/'refund.parquet', [common, dict(common, mtSku='2', selected=False), dict(common, mtSku='3', valid_denominator=False), dict(common, mtSku='4', merchant='0')])}
    rows, amount = collect_rows(paths, 'refund', 'score', 'XNS1')
    assert len(rows) == 1 and amount == Decimal('5.05')
    assert '=BAD' in rows[0] and '13300000000' not in str(rows)


def test_lan_only_returns_records_from_selected_publication(tmp_path):
    store, original, _ = shortage_fixture(tmp_path)
    corrected = store.get_result('shortage','2026-11-18')
    newer = store.save_result('shortage','2026-11-18', corrected['data'], corrected['mapping_version'], 'newer', {}, correction=True)
    published = {'publication_version': 'view-id', 'suppliers':[{'supplier_no':'XNS123', 'supplier':'商颜代号'}], 'days': [{'date': '2026-11-18', 'dashboard_date': '2026-11-19',
                 'metric':'shortage', 'result_id':original, 'detail_version':[original, None, None]}]}

    class Publisher:
        def view(self, version):
            assert version in ('view-id', 'wrong')
            return published

    app = FastAPI()
    install_abnormal_details(app, tmp_path, Publisher())
    client = TestClient(app)
    opts = dict(supplier='XNS123', metric='shortage', start='2026-11-19', end='2026-11-19', publication='view-id')
    actual = client.get('/api/abnormal-details', params=opts).json()
    assert actual['total'] == 3
    assert {r[-1] for r in actual['rows']} == {original}
    assert newer not in str(actual)
    assert client.get('/api/abnormal-details', params=dict(opts, publication='wrong')).status_code == 409


def test_daily_saved_numerator_and_empty_schema_prevent_false_zero(tmp_path):
    store, _, details = shortage_fixture(tmp_path)
    app = FastAPI()
    install_abnormal_details(app, tmp_path)
    client = TestClient(app)
    params = dict(supplier='XNS123', start='2026-11-19', end='2026-11-19')
    path = Path(details['web_shortage'])
    table = pq.read_table(path)
    pq.write_table(table.slice(0,1), path)
    assert client.get('/api/abnormal-details', params=params).json()['sources'][0]['status'] == 'pending'
    pq.write_table(pa.table({'private':pa.array([],type=pa.string())}), path)
    assert client.get('/api/abnormal-details', params=params).json()['sources'][0]['status'] == 'pending'


def test_lan_score_does_not_read_unpublished_live_facts(tmp_path, monkeypatch):
    monkeypatch.setattr('app.abnormal_details.shanghai_clock', lambda: datetime(2026, 11, 20))
    store, original, _ = shortage_fixture(tmp_path, '2026-11-19')
    refresh_local_facts(store, date(2026,11,20))
    visible = {'supplier_no':'XNS123', 'supplier':'商颜代号', 'daily':[]}
    published = {'publication_version':'current', 'supplier_assessment':{'suppliers':[visible]}}

    class Publisher:
        def view(self, _version):
            return published

    app = FastAPI()
    install_abnormal_details(app, tmp_path, Publisher())
    client = TestClient(app)
    opts = dict(supplier='XNS123', metric='shortage', scope='score', start='2026-11-20', end='2026-11-20', publication='current')
    actual = client.get('/api/abnormal-details', params=opts).json()
    assert actual['total'] == 0 and actual['sources'][0]['status'] == 'pending'
    metric = dict(status='current', source_result_ids=[original], business_dates=['2026-11-19'], numerator='1', denominator='3')
    visible['daily'].append(dict(date='2026-11-20', metrics={'shortage':metric}))
    actual = client.get('/api/abnormal-details', params=opts).json()
    assert actual['total'] == 1 and actual['sources'][0]['status'] == 'ready'
    metric['numerator'] = '2'
    actual = client.get('/api/abnormal-details', params=opts).json()
    assert actual['total'] == 0 and actual['sources'][0]['status'] == 'pending'


@pytest.mark.parametrize('legacy,expected', [(False, 1), (True, 2)])
def test_monthly_detail_matches_independent_saved_numerator(tmp_path, monkeypatch, legacy, expected):
    from app.score_monthly import LEGACY_SHORTAGE_VERSION
    monkeypatch.setattr('app.abnormal_details.shanghai_clock', lambda: datetime(2026, 12, 1))
    _, _, details = shortage_fixture(tmp_path)
    batch_path = Path(details['batch_shortage'])
    batch_row = pq.read_table(batch_path).to_pylist()[0]
    pq.write_table(pa.Table.from_pylist([dict(batch_row, 牵牛花sku='batch-only')]), batch_path)
    root = tmp_path/'supplier_score/monthly/2026-11'
    run = '20261201-'+'a'*32
    manifest = root/run/'shortage/2026-11-18/原始重算摘要.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text(encode(dict(business_date='2026-11-18', details=details)), encoding='utf-8')
    day = dict(business_date='2026-11-18', rows=[dict(supplier_no='XNS123', numerator=str(expected), denominator='3')])
    result = dict(version=LEGACY_SHORTAGE_VERSION if legacy else MONTH_VERSION, month='2026-11', run_id=run, status='complete',
                  period={'start':'2026-11-19','end':'2026-11-30'}, sources={'metrics':{'shortage':{'days':[day]}}})
    result['result_sha256'] = sha256(encode(result).encode()).hexdigest()
    (root/'latest.json').write_text(encode(result), encoding='utf-8')
    app = FastAPI()
    install_abnormal_details(app, tmp_path)
    client = TestClient(app)
    params = dict(supplier='XNS123', scope='monthly', month='2026-11', start='2026-11-19', end='2026-11-20',
                  monthly_version=result['result_sha256'])
    response = client.get('/api/abnormal-details', params=params)
    data = response.json()
    assert data['total'] == expected and data['rows'][0][-1] == run
    assert [s['status'] for s in data['sources']] == ['ready', 'pending']
    assert public_results(tmp_path)[0]['result_version'] == result['result_sha256']
    assert client.get('/api/abnormal-details', params=dict(params, monthly_version='f'*64)).status_code == 409


def test_procurement_and_timeliness_export_the_actual_evidence(tmp_path):
    common = dict(supplier_no='XNS1', identity='partner', mtSku='1', 采购渠道='1688', 渠道订单编号='000002',
                  支付时间='2026-11-01 12:00:00', 发货时间='2026-11-04 12:00:00', 揽收时间='2026-11-02 12:00:00', 备注状态='超时发货', 时效依据='48H发货')
    late = {'timeliness_orders': write(tmp_path/'time.parquet', [common, dict(common, mtSku='2', 备注状态='准时发货')])}
    rows, count = collect_rows(late, 'late', 'score', 'XNS1')
    assert count == 1 and rows[0][-4:] == ['2026-11-04 12:00:00', '2026-11-02 12:00:00', '2026-11-04 12:00:00', '超过48小时']
    record = dict(supplier_no='XNS1', identity='partner', sku='1', order_no='000002', channel='web', included=False, issues='副本字段冲突：private')
    procurement = {'procurement_exceptions': write(tmp_path/'purchase.parquet', [record, dict(record, supplier_no='XNS2')])}
    rows, count = collect_rows(procurement, 'procurement', 'daily', 'XNS1')
    assert rows == [['1','网采','000002','否','副本字段冲突']]
