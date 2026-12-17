from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace
import json
import pytest
from app.monthly_workflow import MonthlyWorkflow,combine_orders

class Backend:
    def __init__(self):self.calls=[];self.missing=set();self.version=1
    def cohort(self,month,purpose):
        self.calls.append('cohort:'+purpose)
        if purpose in self.missing:raise ValueError('错过观察日且无冻结名单')
        return {'path':'cohort-'+purpose,'id':purpose}
    def batch(self,month,role,observation):
        key=role+':'+observation;self.calls.append(key)
        if key in self.missing:raise FileNotFoundError('等待完整双源')
        return {'id':key}
    def neutral(self,month):self.calls.append('neutral');return {'waiting':True,'message':'既有进程准备中'}
    def shortage(self,month,cohort):self.calls.append('shortage');return {'complete':True,'supplier_rows':[]}
    def orders(self,month,batches,cohort,metrics,label):
        self.calls.append(label)
        return {'version':'orders','month':month,'cohort':{'sha256':'seven'},'supplier_rows':[],'source_batches':{k:v['id'] for k,v in batches.items()},'metric_statuses':{m:{'complete':True} for m in metrics},'selected_metrics':metrics,'fine_basis_complete':True}
    def candidate(self,month,cohort,shortage,orders):self.calls.append('candidate');return {'id':'candidate-'+str(self.version),'data':{'inputs':{'orders':orders}}}
    def comparison(self,month,primary,comparison,cohorts):self.calls.append('comparison');return {'order_diff_complete':True}

def service(tmp_path,backend=None,day='2026-11-02'):
    auto=SimpleNamespace(config={'enabled':True,'start_time':'08:30','retry_minutes':15},status=lambda:{'busy':False})
    jobs=SimpleNamespace(list=lambda:[])
    return MonthlyWorkflow(tmp_path,auto,jobs,None,backend=backend or Backend(),clock=lambda:datetime.fromisoformat(day+'T09:00:00+08:00'))

def test_before_dates_never_reads_future_sources_or_prepares_candidate(tmp_path):
    m=service(tmp_path);m.run_once('2026-10');calls=m.backend.calls
    assert calls==['neutral']
    s=m.status('2026-10');assert not s['comparison_available']
    assert all(x['status']=='waiting_date' for x in s['steps'] if x['key'] in ('cohort_primary','refund_source'))

def test_refund_source_is_saved_before_primary_cohort_is_due(tmp_path):
    m=service(tmp_path,day='2026-11-03');m.run_once('2026-10')
    assert 'refund:2026-11-03' in m.backend.calls and 'cohort:primary' not in m.backend.calls
    assert 'candidate' not in m.backend.calls

def test_missing_one_source_does_not_block_other_month_metrics_and_reuses_steps(tmp_path):
    b=Backend();b.missing.add('local:2026-11-07');m=service(tmp_path,b,day='2026-11-07');m.run_once('2026-10')
    assert 'orders_refund' in b.calls and 'orders_timeliness' in b.calls and 'orders_procurement' not in b.calls
    assert 'candidate' in b.calls
    count=b.calls.count('orders_timeliness');m.run_once('2026-10');assert b.calls.count('orders_timeliness')==count
    b.missing.clear();m.run_once('2026-10');assert b.calls.count('orders_procurement')==1

def test_restart_reuses_certified_outputs_and_refreshes_external_candidate_only(tmp_path):
    b=Backend();m=service(tmp_path,b,day='2026-11-07');m.run_once('2026-10')
    b.calls.clear();b.version=2;restored=service(tmp_path,b,day='2026-11-07');restored.run_once('2026-10')
    assert not any(x.startswith('orders_') for x in b.calls)
    assert 'candidate' in b.calls

def test_tenth_day_calculation_keeps_primary_cohort_and_comparison_not_published(tmp_path):
    b=Backend();m=service(tmp_path,b,day='2026-11-10');m.run_once('2026-10')
    assert 'cohort:comparison' in b.calls and 'comparison' in b.calls
    assert m.status('2026-10')['comparison_available']
    assert not any('approve' in x or 'ledger' in x for x in b.calls)

def test_disabled_and_outside_scope_do_not_read_sources(tmp_path):
    m=service(tmp_path);m.automation.config['enabled']=False;m.run_once('2026-10');assert m.backend.calls==[]
    assert not m.status('2026-10')['enabled']
    with pytest.raises(ValueError):m.trigger('2026-09')

def test_status_is_read_only_and_daily_jobs_defer_heavy_steps(tmp_path):
    m=service(tmp_path,day='2026-11-07');assert not (tmp_path/'monthly_workflow').exists()
    m.status('2026-10');assert not (tmp_path/'monthly_workflow').exists()
    m.jobs.list=lambda:[{'status':'running'}];m.run_once('2026-10')
    assert 'cohort:primary' in m.backend.calls
    assert not any(x in ('shortage','neutral') or x.startswith('orders_') for x in m.backend.calls)

def test_combine_partial_order_results_does_not_replace_missing_fields_with_zero():
    base={'month':'2026-10','version':'v','cohort':{'sha256':'same'},'supplier_rows':[{'supplier_no':'a','p0':False,'refund':{'numerator':'2','denominator':'10','rate':.2}}], 'metric_statuses':{'refund':{'complete':True}},'selected_metrics':['refund'],'fine_basis_complete':None}
    r=combine_orders([base]);assert r['supplier_rows'][0]['refund']['rate']==.2
    assert r['supplier_rows'][0]['procurement']['amount'] is None and not r['metric_statuses']['timeliness']['complete']
    other={**base,'cohort':{'sha256':'wrong'}}
    with pytest.raises(ValueError,match='名单'):combine_orders([base,other])

def test_combine_keeps_selected_daily_contributions_and_rejects_mixed_p0():
    def part(metric):
        return dict(month='2026-10',version='v',cohort={'sha256':'same'},p0_version='oct',selected_metrics=[metric],supplier_rows=[],
            metric_statuses={metric:{'complete':True}},daily_contributions={m:[{'real':metric}] if m==metric else [] for m in ('refund','timeliness','procurement')})
    items=[part(m) for m in ('refund','timeliness','procurement')];r=combine_orders(items)
    assert all(r['daily_contributions'][m]==[{'real':m}] for m in ('refund','timeliness','procurement'))
    items[-1]['p0_version']='other'
    with pytest.raises(ValueError,match='P0'):combine_orders(items)

def test_neutral_progress_of_another_locked_source_cannot_claim_ready(tmp_path):
    from app.monthly_workflow import WorkflowBackend,atomic
    p=tmp_path/'monthly_preparation/2026-10';atomic(p/'inputs/十月独立月来源包.json',{'days':[]})
    atomic(p/'shortage_progress.json',{'month':'2026-10','completed_days':{str(i):{} for i in range(31)},'package_sha256':'old','engine_sha256':'old'})
    m=service(tmp_path);backend=WorkflowBackend(m)
    with pytest.raises(ValueError,match='来源包|引擎'):backend.neutral('2026-10')
