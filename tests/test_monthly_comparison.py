"""七日正式与十日对照的隔离纯函数验收。"""
from copy import deepcopy
import importlib
import json

import pytest
from openpyxl import load_workbook


def candidates():
    row = dict(supplier_no='S1', supplier='甲', owner='张', p0=False,
               timeliness=dict(numerator='995', denominator='1000', rate=.995),
               procurement=dict(amount='1000'), refund=dict(numerator='5', denominator='100', rate=.05),
               late_sku_count=5, merchant_refund_sku_count=1, untimely_net_amount='20')
    first = dict(month='2026-10', version='orders-v1', observation_date='2026-11-07',
                 cohort=dict(sha256='seven'), p0_version='oct-p0', rule_version='rules-1',
                 engine_sources=[dict(path='archive/assessment_rules.py', sha256='rule-sha'), dict(path='archive/timeliness.py', sha256='time-sha')],
                 selected_metrics=['timeliness', 'procurement', 'refund'], complete=True,
                 supplier_rows=[row], source_batches=dict(payment='seven-payment', local='seven-local', refund='three-refund'),
                 order_rows=[dict(supplier_no='S1', channel='1688', order_no='o1', sku='A', status='待发货'),
                             dict(supplier_no='S1', channel='PDD', order_no='o2', sku='B', status='已发货')])
    second = deepcopy(first)
    second['observation_date'] = '2026-11-10'
    second['source_batches'].update(payment='ten-payment', local='ten-local')
    second['supplier_rows'][0]['timeliness'] = dict(numerator='990', denominator='1000', rate=.99)
    second['supplier_rows'][0]['procurement']['amount'] = '1010'
    second['order_rows'] = [dict(supplier_no='S1', channel='1688', order_no='o1', sku='A', status='已发货'),
                            dict(supplier_no='S1', channel='1688', order_no='o3', sku='C', status='待发货')]
    return first, second


def compare(*args, **kwargs):
    return importlib.import_module('app.monthly_comparison').compare_month_orders(*args, **kwargs)


def test_supplier_metrics_and_penalty_transition_preserve_both_versions():
    a,b=candidates();before=deepcopy((a,b));r=compare(a,b)
    row=r['supplier_differences'][0]
    assert row['metrics']['procurement.amount']==dict(primary='1000', comparison='1010', delta='10')
    assert row['metrics']['timeliness.rate']['delta']=='-0.005'
    assert r['penalty_changes'][0]['timeliness']==dict(primary_band='免罚', comparison_band='未准时净额×10%', primary_amount='0.00', comparison_amount='2.00', delta='2.00', band_changed=True)
    assert r['primary']==a and r['comparison']==b and (a,b)==before
    assert r['can_publish'] is False and r['comparison_is_truth'] is False
    json.dumps(r,ensure_ascii=False,allow_nan=False)


def test_order_sku_differences_include_added_removed_and_changed():
    r=compare(*candidates());rows=r['order_sku_differences']
    assert {x['change'] for x in rows}=={'新增','移除','变化'}
    changed=next(x for x in rows if x['change']=='变化')
    assert changed['order_no']=='o1' and changed['changed_fields']==['status']
    assert r['order_diff_complete'] is True

def test_negative_procurement_net_is_preserved_without_blocking_month_comparison():
    a,b=candidates();a['supplier_rows'][0]['procurement']['amount']='-5';b['supplier_rows'][0]['procurement']['amount']='-1'
    r=compare(a,b)
    assert r['supplier_differences'][0]['metrics']['procurement.amount']==dict(primary='-5',comparison='-1',delta='4')
    assert r['order_diff_complete'] and r['can_publish'] is False


@pytest.mark.parametrize('field,value', [('month','2026-09'), ('cohort',dict(sha256='ten')), ('p0_version','new'), ('rule_version','new'), ('version','new'), ('selected_metrics',['refund']), ('engine_sources',[dict(path='timeliness.py',sha256='changed')])])
def test_reject_changed_fixed_context(field,value):
    a,b=candidates();b[field]=value
    with pytest.raises(ValueError):compare(a,b)


@pytest.mark.parametrize('day',['2026-11-07','2026-11-09','2026-12-10'])
def test_comparison_observation_must_be_next_month_tenth(day):
    a,b=candidates();b['observation_date']=day
    with pytest.raises(ValueError,match='观察'):compare(a,b)


def test_tenth_cohort_only_reports_membership_and_owner_effects():
    a,b=candidates()
    seven=dict(id='7',snapshot_date='2026-11-07',cohort=[dict(supplier_no='S1',owner='张')],aliases={'甲店':'S1'})
    ten=dict(id='10',snapshot_date='2026-11-10',cohort=[dict(supplier_no='S1',owner='李'),dict(supplier_no='S2',owner='王')],aliases={'甲店':'S1','乙店':'S2'})
    r=compare(a,b,primary_cohort=seven,comparison_cohort=ten)
    assert r['cohort_impact']['added']==[dict(supplier_no='S2',owner='王')]
    assert r['cohort_impact']['changed'][0]['supplier_no']=='S1'
    assert [x['supplier_no'] for x in r['supplier_differences']]==['S1']
    assert r['cohort_impact']['affects_order_comparison'] is False


def test_missing_details_is_unknown_and_missing_facts_never_become_zero():
    a,b=candidates();del b['order_rows'];b['supplier_rows'][0]['timeliness']=dict(numerator=None,denominator=None,rate=None)
    b['supplier_rows'][0]['procurement']['amount']=None;b['complete']=False
    r=compare(a,b)
    assert not r['order_diff_complete'] and r['order_sku_differences']==[]
    assert r['supplier_differences'][0]['metrics']['procurement.amount']['delta'] is None
    assert r['penalty_changes'][0]['timeliness']['comparison_amount'] is None


def test_duplicate_order_sku_rows_are_compared_as_multisets():
    a,b=candidates();b['order_rows']=deepcopy(a['order_rows']);b['order_rows'].append(deepcopy(b['order_rows'][0]))
    r=compare(a,b)
    assert len(r['order_sku_differences'])==1
    assert r['order_sku_differences'][0]['primary_count']==1 and r['order_sku_differences'][0]['comparison_count']==2


def test_missing_fixed_identity_or_malformed_metrics_are_rejected():
    a,b=candidates();a['cohort']={};b['cohort']={}
    with pytest.raises(ValueError):compare(a,b)
    a,b=candidates();b['supplier_rows'][0]['timeliness']['rate']=float('nan')
    with pytest.raises(ValueError):compare(a,b)


def test_zero_denominator_has_no_rate_but_complete_exemption_is_zero():
    a,b=candidates()
    for r in (a,b):r['supplier_rows'][0]['timeliness']=dict(numerator='0',denominator='0',rate=None)
    result=compare(a,b)
    assert result['supplier_differences'][0]['metrics']['timeliness.rate']['delta'] is None
    assert result['penalty_changes'][0]['timeliness']['primary_amount']=='0.00'


def test_xlsx_export_contains_readable_evidence_and_handles_formula_text(tmp_path):
    m=importlib.import_module('app.monthly_comparison');a,b=candidates();a['supplier_rows'][0]['supplier']='=1+1'
    r=m.compare_month_orders(a,b);target=tmp_path/'对比.xlsx';assert m.export_comparison(r,target)==str(target.resolve())
    wb=load_workbook(target)
    assert {'说明','供应商指标差异','罚档变化','订单SKU差异','名单影响','版本证据'}<=set(wb.sheetnames)
    cells=[c for row in wb['供应商指标差异'] for c in row]
    assert any(c.value=="'=1+1" for c in cells)
    assert not any(c.data_type=='f' for c in cells)
    wb.close()


def partition_file(path,rows):
    import sqlite3
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE order_rows(business TEXT, ordinal INTEGER PRIMARY KEY,payload TEXT)')
        for i,row in enumerate(rows):c.execute('INSERT INTO order_rows VALUES (?,?,?)',('2026-10-01',i,json.dumps(row,ensure_ascii=False)))
    return path


def test_partition_comparison_streams_multiset_and_spills_all_differences(tmp_path):
    m=importlib.import_module('app.monthly_comparison')
    raw=dict(采购渠道='1688',渠道订单编号='1',mtSku='A',供应商名称='甲店',订单状态='待发货',_source_row=2)
    a=partition_file(tmp_path/'a.sqlite3',[raw,dict(raw,_source_row=3),dict(raw,渠道订单编号='2')])
    b=partition_file(tmp_path/'b.sqlite3',[dict(raw,_source_row=90),dict(raw,渠道订单编号='3'),dict(raw,供应商名称='未知',渠道订单编号='outside')])
    before=(a.read_bytes(),b.read_bytes());out=tmp_path/'差异.jsonl'
    r=m.compare_order_partitions(a,b,{'甲店':'S1'},output_path=out,max_in_memory=1)
    assert r['order_diff_complete'] and r['order_diff_count']==3 and r['excluded_unmapped']==dict(primary=0,comparison=1)
    records=[json.loads(x) for x in out.read_text(encoding='utf-8').splitlines()]
    changed=next(x for x in records if x['order_no']=='1')
    assert changed['primary_count']==2 and changed['comparison_count']==1
    assert changed['primary'][0]['supplier_no']=='S1' and changed['primary'][0]['row_count']==2
    assert r['order_sku_differences']==[] and r['order_diff_jsonl']==str(out.resolve())
    assert (a.read_bytes(),b.read_bytes())==before
    full=compare(*candidates());full.update(r);m.export_comparison(full,tmp_path/'分区对比.xlsx')
    wb=load_workbook(tmp_path/'分区对比.xlsx');assert wb['订单SKU差异'].max_row==4;wb.close()


def test_partition_source_metadata_alone_never_creates_business_changes(tmp_path):
    m=importlib.import_module('app.monthly_comparison')
    row=dict(采购渠道='1688',渠道订单编号='o',mtSku='A',供应商名称='甲店',支付时间='2026-10-01 00:00:00')
    a=partition_file(tmp_path/'a.sqlite3',[dict(row,_source_file='7.xlsx',_source_row=1)])
    b=partition_file(tmp_path/'b.sqlite3',[dict(row,_source_file='10.xlsx',_source_row=99)])
    r=m.compare_order_partitions(a,b,{'甲店':'S1'})
    assert r['order_diff_count']==0 and r['order_sku_differences']==[] and r['order_diff_jsonl'] is None


def test_penalty_rounding_uses_confirmed_half_up_rule():
    a,b=candidates()
    for r in (a,b):r['supplier_rows'][0]['refund']['numerator']='0.05'
    result=compare(a,b)
    assert result['penalty_changes'][0]['refund']['primary_amount']=='0.01'


def test_new_cohort_cannot_masquerade_as_primary_cohort():
    a,b=candidates()
    seven=dict(id='7',snapshot_date='2026-11-07',cohort=[dict(supplier_no='UNRELATED')])
    ten=dict(id='10',snapshot_date='2026-11-10',cohort=[dict(supplier_no='UNRELATED')])
    with pytest.raises(ValueError,match='名单'):compare(a,b,primary_cohort=seven,comparison_cohort=ten)


def test_existing_month_candidate_contract_accepts_daily_observation_and_rule_hash():
    a,b=candidates()
    for candidate,day in ((a,'2026-11-07'),(b,'2026-11-10')):
        del candidate['observation_date'];del candidate['rule_version'];del candidate['order_rows']
        candidate['daily_contributions']=dict(timeliness=[dict(observation_date=day)],refund=[dict(observation_date='2026-11-03')])
    r=compare(a,b)
    assert len(r['supplier_differences'])==1 and not r['order_diff_complete']


def test_partition_compares_supplier_attribution_without_turning_tenth_cohort_into_scope(tmp_path):
    m=importlib.import_module('app.monthly_comparison')
    row=dict(采购渠道='1688',渠道订单编号='o',mtSku='A',供应商名称='甲店',订单状态='已发货')
    a=partition_file(tmp_path/'a.sqlite3',[row]);b=partition_file(tmp_path/'b.sqlite3',[dict(row,供应商名称='乙店')])
    result=m.compare_order_partitions(a,b,{'甲店':'S1','乙店':'S2'})
    assert 'supplier_no' in result['order_sku_differences'][0]['changed_fields']


def test_source_metadata_only_and_duplicate_ordering_are_ignored_in_pure_comparison():
    a,b=candidates();b['order_rows']=list(reversed(deepcopy(a['order_rows'])))
    for i,row in enumerate(b['order_rows']):row['_source_row']=i+99
    assert compare(a,b)['order_sku_differences']==[]


def test_xlsx_long_order_evidence_is_split_without_silent_truncation(tmp_path):
    m=importlib.import_module('app.monthly_comparison');a,b=candidates()
    b['order_rows'][0]['status']='甲'*40000
    r=compare(a,b);m.export_comparison(r,tmp_path/'长明细.xlsx')
    wb=load_workbook(tmp_path/'长明细.xlsx');ws=wb['订单SKU差异']
    pieces=[row[8].value or '' for row in list(ws.iter_rows())[1:] if row[1].value=='o1']
    evidence=''.join(pieces)
    assert evidence.count('甲')==40000
    wb.close()


def test_partition_comparison_provides_pause_points_without_modifying_sources(tmp_path):
    m=importlib.import_module('app.monthly_comparison')
    row=dict(采购渠道='1688',渠道订单编号='o',mtSku='A',供应商名称='甲店')
    a=partition_file(tmp_path/'a.sqlite3',[row]);b=partition_file(tmp_path/'b.sqlite3',[dict(row,订单状态='已发货')]);calls=[]
    r=m.compare_order_partitions(a,b,{'甲店':'S1'},progress=calls.append)
    assert r['order_diff_count']==1 and len(calls)>=3
    def stop(message):raise InterruptedError('日任务优先，测试中断')
    with pytest.raises(InterruptedError):m.compare_order_partitions(a,b,{'甲店':'S1'},progress=stop)


def test_export_keeps_payment_and_local_order_differences_distinguishable(tmp_path):
    m=importlib.import_module('app.monthly_comparison');r=compare(*candidates())
    original=deepcopy(r['order_sku_differences'][0]);raw=tmp_path/'merged.jsonl'
    raw.write_text('\n'.join(json.dumps(dict(original,role=role),ensure_ascii=False) for role in ('payment','local')),encoding='utf-8')
    r['order_diff_jsonl']=str(raw);m.export_comparison(r,tmp_path/'角色对比.xlsx')
    wb=load_workbook(tmp_path/'角色对比.xlsx');rows=list(wb['订单SKU差异'].values);headers=list(rows[0])
    assert '来源角色' in headers
    col=headers.index('来源角色')
    assert {row[col] for row in rows[1:]}=={'支付','渠道下单'}
    wb.close()


def test_partition_input_guard_runs_by_five_thousand_rows(tmp_path):
    m=importlib.import_module('app.monthly_comparison')
    row=dict(采购渠道='1688',渠道订单编号='o',mtSku='A',供应商名称='甲店')
    a=partition_file(tmp_path/'a.sqlite3',[row]*5001);b=partition_file(tmp_path/'b.sqlite3',[row])
    calls=[];m.compare_order_partitions(a,b,{'甲店':'S1'},progress=calls.append)
    assert calls.count('订单观察差异：读取分区')==1
