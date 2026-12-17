from copy import deepcopy
from io import BytesIO

import pytest
from openpyxl import Workbook

from app.feedback import FeedbackStore
from app.storage import ResultStore


def snapshot():
    return dict(id='current-roster', month='2026-10', purpose='review',
                cohort=[dict(supplier_no='A', supplier_name='甲'), dict(supplier_no='B', supplier_name='乙')],
                score_aliases={'甲': 'A', '旧甲': 'A', '乙': 'B', '已退': 'C'}, score_alias_conflicts={})


def committed(tmp_path, rows, start='2026-10-01', end='2026-10-11'):
    store = FeedbackStore(ResultStore(tmp_path/'data.sqlite3'), tmp_path/'feedback')
    wb=Workbook();ws=wb.active;ws.title='供应商评分'
    ws.append(['考核周期','供应商代号','最终得分'])
    for code, score in rows:ws.append([start+'-'+end,code,score])
    wb.create_sheet('原声示例').append(['周期','供应商代号','商品名称','SPU','反馈内容'])
    stream=BytesIO();wb.save(stream)
    version=store.commit(store.preview(stream.getvalue(),start,end,'period','原始评分.xlsx')['preview_id'])
    return store, version


def test_review_first_special_period_is_counted_once_and_missing_periods_stay_missing(tmp_path):
    from app.monthly_feedback import review_weeks
    store, version=committed(tmp_path,[('甲',0)])
    before=deepcopy(store.get(version['id']))
    weeks=review_weeks(store,'2026-10',snapshot())
    assert [r['start'] for r in weeks]==['2026-10-05','2026-10-12','2026-10-19','2026-10-26']
    assert weeks[0]['feedback']==version['id'] and weeks[0]['binding']['inline'] is True
    data=weeks[0]['binding']['data']
    assert (data['evidence_start'],data['evidence_end'])==('2026-10-01','2026-10-11')
    actual,default=data['records']
    assert (actual['supplier_no'],actual['score'],actual['raw_code'],actual['defaulted'],actual['week_points'])==('A','0','甲',False,'-5')
    assert (actual['source_sheet'],actual['source_row'])==('供应商评分',2)
    assert actual['raw']==before['data']['scores'][0]['raw']
    assert (default['supplier_no'],default['score'],default['raw_code'],default['defaulted'],default['week_points'])==('B','5',None,True,'2')
    assert all(w['feedback'] is None and w['binding'] is None for w in weeks[1:])
    assert store.get(version['id'])==before


def test_normal_week_maps_exact_aliases_and_preserves_unknown_and_outside_audit(tmp_path):
    from app.monthly_feedback import review_weeks
    store,_=committed(tmp_path,[('旧甲',3),('已退',1),('甲 ',0),('未知',2)],'2026-10-12','2026-10-18')
    # 导入器会去空格，故为精确匹配边界使用持久化版本的独立读取副本。
    version=store.latest('period','2026-10-12','2026-10-18')
    version['data']['scores'][2]['code']='甲 '
    class Source:
        def latest(self,kind,start,end):return version if start=='2026-10-12' else None
    weeks=review_weeks(Source(),'2026-10',snapshot())
    data=weeks[1]['binding']['data']
    assert weeks[0]['binding'] is None
    assert data['evidence_start']=='2026-10-12' and data['evidence_end']=='2026-10-18'
    assert data['records'][0]['score']=='3' and data['records'][0]['week_points']=='0'
    assert [r['raw_code'] for r in data['outside_scores']]==['已退','甲 ','未知']
    assert data['outside_scores'][0]['supplier_no']=='C'


@pytest.mark.parametrize('case',['duplicate','conflict','empty','count','negative','high','infinite'])
def test_invalid_import_or_ambiguous_identity_cannot_turn_into_default_five(tmp_path,case):
    from app.monthly_feedback import review_weeks
    store,_=committed(tmp_path,[('甲',2)])
    version=store.latest('period','2026-10-01','2026-10-11');roster=snapshot()
    if case=='duplicate':
        version['data']['scores'].append(dict(code='旧甲',score='1'));version['data']['score_count']=2;version['score_count']=2
    elif case=='conflict':roster['score_alias_conflicts']={'甲':['A','B']}
    elif case=='empty':version['data']['scores']=[];version['data']['score_count']=0;version['score_count']=0
    elif case=='count':version['data']['score_count']=2;version['score_count']=2
    else:version['data']['scores'][0]['score']={'negative':'-1','high':'6','infinite':'NaN'}[case]
    class Source:
        def latest(self,kind,start,end):return version if start=='2026-10-01' else None
    with pytest.raises(ValueError):review_weeks(Source(),'2026-10',roster)


def test_binding_identity_changes_with_roster_original_version_and_policy_inputs(tmp_path):
    from app.monthly_feedback import review_weeks
    store,_=committed(tmp_path,[('甲',4)])
    original=review_weeks(store,'2026-10',snapshot())[0]['binding']['id']
    assert review_weeks(store,'2026-10',snapshot())[0]['binding']['id']==original
    other=snapshot();other['id']='different-roster'
    assert review_weeks(store,'2026-10',other)[0]['binding']['id']!=original
    committed(tmp_path,[('甲',1)])
    assert review_weeks(store,'2026-10',snapshot())[0]['binding']['id']!=original


@pytest.mark.parametrize('month,purpose',[('2026-11','review'),('2026-10','primary'),('2026-10','comparison')])
def test_review_policy_requires_explicit_october_review(tmp_path,month,purpose):
    from app.monthly_feedback import review_weeks
    store=FeedbackStore(ResultStore(tmp_path/'data.sqlite3'),tmp_path/'feedback')
    roster=snapshot();roster['purpose']=purpose
    with pytest.raises(ValueError):review_weeks(store,month,roster)


def test_missing_special_period_does_not_borrow_natural_week_import(tmp_path):
    from app.monthly_feedback import review_weeks
    store,_=committed(tmp_path,[('甲',0)],'2026-10-05','2026-10-11')
    weeks=review_weeks(store,'2026-10',snapshot())
    assert weeks[0]==dict(start='2026-10-05',feedback=None,binding=None)


@pytest.mark.parametrize('score,points',[(0,'-5'),(1,'-5'),(2,'0'),(3,'0'),(4,'2'),(5,'2')])
def test_actual_week_score_and_reward_are_preserved_across_valid_range(tmp_path,score,points):
    from app.monthly_feedback import review_weeks
    store,_=committed(tmp_path,[('甲',score)],'2026-10-26','2026-11-01')
    record=review_weeks(store,'2026-10',snapshot())[3]['binding']['data']['records'][0]
    assert record['score']==str(score) and record['week_points']==points and record['defaulted'] is False


def test_binding_identity_includes_rule_version_and_policy(tmp_path,monkeypatch):
    import app.monthly_feedback as m
    store,_=committed(tmp_path,[('甲',3)])
    original=m.review_weeks(store,'2026-10',snapshot())[0]['binding']['id']
    monkeypatch.setattr(m,'RULE_VERSION','changed-rule')
    changed_rule=m.review_weeks(store,'2026-10',snapshot())[0]['binding']['id']
    assert changed_rule!=original
    monkeypatch.setattr(m,'POLICY','changed-policy')
    assert m.review_weeks(store,'2026-10',snapshot())[0]['binding']['id']!=changed_rule
