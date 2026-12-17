from datetime import timedelta
from decimal import Decimal
import pytest
from app.refund import evaluate, calculate_refund

def row(**changes):
    r={'支付时间':'2026-09-23 00:00:00','采购渠道':'1688','渠道订单编号':'o','mtSku':'s','支付状态':'先款已支付','订单状态':'已完成','快递签收时间':'2026-09-24 00:00:00','订单商品实际补货数':'2','采购成本/元':'10.25','一级申请原因':'质量问题\n不想买了','退款状态':'退款成功\n退款成功','退款金额/元':'3\n5','退款时间':'2026-09-25 00:00:00\n','_source_sheet':'订单','_source_row':2}
    r.update(changes);return r

def test_whole_row_success_amount_and_merchant_priority():
    d=evaluate(row(),'2026-09-23')
    assert d['denominator']==Decimal('20.50')
    assert d['merchant']==Decimal('8')

@pytest.mark.parametrize('hours,expected',[(24,'0'),(25,'8')])
def test_24_hour_boundary(hours,expected):
    from datetime import datetime
    d=evaluate(row(**{'退款时间':str(datetime(2026,9,23)+timedelta(hours=hours))}),'2026-09-23')
    assert d['merchant']==Decimal(expected)

@pytest.mark.parametrize('days,expected',[(22,'8'),(23,'0')])
def test_22_day_boundary(days,expected):
    from datetime import datetime
    d=evaluate(row(**{'退款时间':str(datetime(2026,9,24)+timedelta(days=days))}),'2026-09-23')
    assert d['merchant']==Decimal(expected)

def test_full_refund_excluded_and_original_denominator():
    assert evaluate(row(**{'支付状态':'全额退款'}),'2026-09-23')['denominator']==0
    assert evaluate(row(),'2026-09-23')['denominator']==Decimal('20.50')

@pytest.mark.parametrize('amount',['bad','NaN','Infinity'])
def test_invalid_success_amount_is_explicit_error(amount):
    with pytest.raises(ValueError,match='成功金额不可解析'):
        evaluate(row(**{'退款金额/元':amount}),'2026-09-23')

def test_wrong_p0_month_rejected(tmp_path):
    with pytest.raises(ValueError,match='P0月份'):
        calculate_refund({'business_date':'2026-09-23','observation_date':'2026-10-23','p0_month':'2026-10'},tmp_path,['s'])

def test_observation_must_mature(tmp_path):
    with pytest.raises(ValueError,match='观察'):
        calculate_refund({'business_date':'2026-09-23','observation_date':'2026-10-22'},tmp_path)

def test_first_row_claim_and_missing_p0(tmp_path,monkeypatch):
    import app.refund as engine
    source=tmp_path/'orders.xlsx';source.write_text('fixture')
    monkeypatch.setattr(engine,'iter_rows',lambda *a,**k:iter([row(),row(**{'退款金额/元':'100'})]))
    result=calculate_refund({'business_date':'2026-09-23','observation_date':'2026-10-23','orders_path':str(source)},tmp_path/'out')
    metric=next(m for m in result['metrics'] if m['key']=='refund')
    assert metric['numerator']=='8' and metric['denominator']=='20.50'
    assert result['provenance']['p0_status']=='待清单'
    assert result['provenance']['counts']['duplicate_rows']==1

def test_supplied_empty_p0_has_real_zero_groups(tmp_path,monkeypatch):
    import app.refund as engine
    source=tmp_path/'orders.xlsx';source.write_text('fixture')
    monkeypatch.setattr(engine,'iter_rows',lambda *a,**k:iter([row()]))
    result=calculate_refund({'business_date':'2026-09-23','observation_date':'2026-10-23','orders_path':str(source)},tmp_path/'out',[])
    for role in ('supplier_rows','owner_rows'):
        zeros=[r for r in result[role] if r['p0']]
        assert len(zeros)==1
        assert zeros[0]['numerator']=='0' and zeros[0]['denominator']=='0' and zeros[0]['rate'] is None

@pytest.mark.parametrize('cost',['','bad','NaN','Infinity'])
def test_valid_order_missing_amount_blocks_result(tmp_path,monkeypatch,cost):
    import app.refund as engine
    source=tmp_path/'orders.xlsx';source.write_text('fixture')
    monkeypatch.setattr(engine,'iter_rows',lambda *a,**k:iter([row(**{'采购成本/元':cost})]))
    with pytest.raises(ValueError,match='有效.*金额缺失'):
        calculate_refund({'business_date':'2026-09-23','observation_date':'2026-10-23','orders_path':str(source)},tmp_path/'out')


def test_pdd_is_excluded_from_both_amounts_and_cannot_block_1688(tmp_path, monkeypatch):
    import app.refund as engine

    source = tmp_path / 'orders.xlsx'
    source.write_text('fixture')
    pdd = row(**{'采购渠道': ' pdd ', '退款金额/元': 'bad', '采购成本/元': 'bad'})
    excluded = evaluate(pdd, '2026-09-23')
    assert not excluded['valid_denominator']
    assert excluded['denominator'] == excluded['merchant'] == 0
    monkeypatch.setattr(engine, 'iter_rows', lambda *a, **k: iter([pdd, row()]))
    result = calculate_refund(
        {'business_date': '2026-09-23', 'observation_date': '2026-10-23', 'orders_path': str(source)},
        tmp_path / 'out',
    )
    metric = next(m for m in result['metrics'] if m['key'] == 'refund')
    assert metric['numerator'] == '8' and metric['denominator'] == '20.50'
    assert result['provenance']['counts']['excluded_channel_rows'] == 1


def test_1688_non_collective_orders_are_reported_as_link(tmp_path, monkeypatch):
    import pyarrow.parquet as pq
    import app.refund as engine

    source = tmp_path / 'orders.xlsx'
    source.write_text('fixture')
    mapping = tmp_path / 'mapping.xlsx'
    mapping.write_text('fixture')
    monkeypatch.setattr(engine, 'load_mapping', lambda *a: {
        'suppliers': {
            'collective': {'identity': 'partner'},
            'known-link': {'identity': 'link'},
            'unclassified': {'identity': 'pending'},
        },
    })
    rows = [
        row(**{'供应商名称': name, '渠道订单编号': str(i)})
        for i, name in enumerate(('collective', 'known-link', 'unclassified', 'absent'))
    ]
    rows.append(row(**{'采购渠道': 'PDD', '渠道订单编号': 'pdd', '供应商名称': 'absent'}))
    result = calculate_refund({
        'business_date': '2026-09-23', 'observation_date': '2026-10-23',
        'orders_path': str(source), 'mapping_path': str(mapping), 'mapping_date': '2026-10-23',
    }, tmp_path / 'out', ['s'], reader=lambda *a, **k: iter(rows))
    metrics = {m['key']: m for m in result['metrics']}
    for suffix in ('', '_p0'):
        assert [metrics[k + suffix]['denominator'] for k in ('refund', 'partner', 'link', 'pending')] == [
            '82.00', '20.50', '61.50', '0',
        ]
        assert metrics['link' + suffix]['numerator'] == '24'
    details = pq.read_table(result['details']['refund_orders'], columns=['identity']).column('identity').to_pylist()
    assert details == ['partner', 'link', 'link', 'link']
