import json
from datetime import date
import pytest


def test_effective_metrics_and_confirmations_are_not_pending_again():
    from app.assessment_rules import describe_rules
    r=describe_rules()
    assert r['timeliness_basis']=='shipping48h'
    assert r['metrics_effective'] is True
    assert r['redline_lookback_days']==180
    assert r['monthly_no_violation_confirmation_required'] is True
    pending=' '.join(x['question'] for x in r['logic_review']['pending'])
    assert '是否也统一改为48小时内揽收' not in pending
    assert '6个自然月还是180天' not in pending
    assert '是否可作为十月正式处罚依据' not in pending


def test_monthly_redline_clear_requires_explicit_new_confirmation(tmp_path):
    from tests.test_manual_violations import store
    m=store(tmp_path)
    assert m.summary('2026-11')['redline_clear'] is False
    ordinary=m.review('2026-11','复核人','普通违规资料完整')
    assert m.summary('2026-11')['complete']
    assert m.summary('2026-11')['redline_clear'] is False
    both=m.review('2026-11','复核人','人工资料完整且本月无红线',redline_clear=True)
    assert both['id']!=ordinary['id']
    assert m.summary('2026-11')['redline_clear'] is True
    assert m.for_report(both['id'],'XNS-1')['redline_clear'] is True
    assert m.summary('2026-12')['redline_clear'] is False
    with pytest.raises(ValueError):m.review('2026-12','复核','依据',redline_clear='true')


def test_pending_other_terms_and_redline_review_do_not_block_metric_calculation(tmp_path):
    from tests.test_monthly_reports import fixture
    from app.inputs import fingerprint
    service,store,f,b,manual,cohort,shortage,orders=fixture(tmp_path)
    service.today='2026-12-07';manual.clock=lambda:date(2026,12,7)
    snapshot=json.loads(cohort.read_text(encoding='utf-8'));snapshot['snapshot_date']='2026-12-07';cohort.write_text(json.dumps(snapshot),encoding='utf-8')
    for source in [shortage,orders]:source.update(month='2026-11',cohort=fingerprint(cohort,'monthly_cohort'))
    manual.review('2026-11','复核','普通违规资料完整')
    first=service.prepare('2026-11',cohort,shortage=shortage,orders=orders)
    row=first['data']['supplier_rows'][0]
    assert row['metrics_complete'] and row['fines']['shortage']=='25.00'
    assert row['fine_basis']['redline_complete'] is False
    manual.review('2026-11','复核','人工资料完整且无红线违规',redline_clear=True)
    second=service.prepare('2026-11',cohort,shortage=shortage,orders=orders)
    assert second['id']!=first['id']
    assert second['data']['supplier_rows'][0]['fine_basis']['redline_complete'] is True


@pytest.mark.parametrize('states',[(False,True,False),(True,False,True)])
def test_redline_confirmation_can_change_back_with_same_reviewer_and_evidence(tmp_path,states):
    from tests.test_manual_violations import store
    m=store(tmp_path);identities=[]
    for value in states:
        record=m.review('2026-11','同一复核人','同一依据',redline_clear=value)
        identities.append(record['id'])
        assert m.summary('2026-11')['redline_clear'] is value
        assert m.review('2026-11','同一复核人','同一依据',redline_clear=value)['id']==record['id']
    assert len(set(identities))==3
