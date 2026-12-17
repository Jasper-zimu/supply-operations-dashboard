"""历史候选：日期合同、同日选源、隔离保存及复跑测试。"""
import json
import os
import subprocess
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import importlib.util
import io
from contextlib import redirect_stderr
from unittest.mock import patch
from app import historical_candidates as hc
from app.storage import ResultStore
from tests.test_procurement import book, HEAD, row


def obj(system='primateExcel', span='20260901-20260901', day='02', role='支付'):
    return dict(key=f'env/prod/{system}/202609/{day}/order/export/file/{role}时间订单详情{span}.xlsx',size=1,etag='a',last_modified=1)


class HistoricalTests(unittest.TestCase):
    def test_state_execution_fields_must_match_frozen_plan_before_any_write(self):
        from copy import deepcopy
        with TemporaryDirectory() as tmp:
            p=Path(tmp);formal=p/'formal';formal.mkdir()
            folder=p/'batch';folder.mkdir();rule=folder/'rules';rule.write_bytes(b'rules')
            task=dict(metric='shortage',business_date='2026-09-01',observation_date='2026-09-02',sources={'supply_path':[obj()]},status='ready')
            config=dict(formal_root=str(formal.resolve()),rules=hc.fingerprint(rule,'rules'),srm_files=[],engine_files=[],p0=None,tasks=[task])
            hc.write_json(folder/'批次配置.json',config)
            for change in ('source','metric','business_date','observation_date','remove','duplicate'):
                tasks=deepcopy(config['tasks'])
                if change=='source':tasks[0]['sources']['supply_path'][0].update(key='late.xlsx',etag='late')
                elif change in ('metric','business_date','observation_date'):tasks[0][change]='changed'
                elif change=='remove':tasks=[]
                else:tasks.append(deepcopy(tasks[0]))
                hc.write_json(folder/'状态.json',dict(batch_id=hc.batch_identity(config),tasks=tasks))
                with self.subTest(change=change),patch.object(hc,'ResultStore',side_effect=AssertionError('拒绝前不得写库')),self.assertRaises(ValueError):
                    hc.run_batch(folder,formal)
                self.assertFalse((folder/'候选.sqlite3').exists())

    def test_state_allows_runtime_updates_but_rejects_reorder_or_duplicate_plan(self):
        from copy import deepcopy
        tasks=[dict(metric='shortage',business_date=day,observation_date='2026-09-03',sources={},status='ready') for day in ('2026-09-01','2026-09-02')]
        config=dict(tasks=tasks)
        state=dict(batch_id=hc.batch_identity(config),tasks=deepcopy(tasks))
        state['tasks'][0].update(status='failed',attempts=2,error_type='ValueError',progress='重试',updated_at='now',result_id='id')
        hc.verify_task_plan(config,state)
        state['tasks'].reverse()
        with self.assertRaises(ValueError):hc.verify_task_plan(config,state)
        config['tasks']=[tasks[0],tasks[0]]
        state=dict(batch_id=hc.batch_identity(config),tasks=deepcopy(config['tasks']))
        with self.assertRaises(ValueError):hc.verify_task_plan(config,state)

    def test_scope_keeps_default244_and_selects_exact_one(self):
        plan=hc.build_plan([],'2026-11-04')
        self.assertEqual(len(hc.scoped_plan(plan)),244)
        selected=hc.scoped_plan(plan,start='2026-10-05',end='2026-10-05',metrics=['refund'])
        self.assertEqual(len(selected),1)
        self.assertEqual((selected[0]['business_date'],selected[0]['metric']),('2026-10-05','refund'))

    def test_scope_rejects_outside_reversed_or_unknown(self):
        for kw in [dict(start='2026-08-31'),dict(end='2026-11-01'),dict(start='2026-10-02',end='2026-10-01'),dict(metrics=['unknown']),dict(metrics=[])]:
            with self.subTest(kw=kw),self.assertRaises(ValueError):hc.scoped_plan([],**kw)

    def test_resume_rejects_scope_options_before_accessing_batch(self):
        script=Path(__file__).resolve().parents[1]/'tools/历史候选补算.py'
        spec=importlib.util.spec_from_file_location('historical_cli_scope',script)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        for args in [['--start','2026-10-05'],['--end','2026-10-05'],['--metrics','refund']]:
            stderr=io.StringIO()
            with patch('sys.argv',[str(script),'--resume','不存在',*args]),redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as error:module.main()
            self.assertEqual(error.exception.code,2)
            self.assertIn('不能同时',stderr.getvalue())

    def test_missing_implementation_is_required(self):
        self.assertTrue(callable(getattr(hc,'build_plan',None)))

    def test_contract_skip_and_future(self):
        p=hc.build_plan([], '2026-11-03', {('shortage','2026-09-01')})
        self.assertEqual(len(p),244)
        lookup={(x['metric'],x['business_date']):x for x in p}
        self.assertEqual(lookup['shortage','2026-09-01']['status'],'skipped_existing')
        self.assertEqual(lookup['refund','2026-10-31']['observation_date'],'2026-11-30')
        self.assertEqual(lookup['refund','2026-10-31']['status'],'waiting_date')
        self.assertEqual(lookup['timeliness','2026-09-01']['observation_date'],'2026-09-04')

    def test_orders_old_narrowest_same_day_and_local_single_day(self):
        narrow=obj(); wide=obj(span='20260801-20260930')
        self.assertEqual(hc.select_order_sources([wide,obj(day='03'),narrow],'2026-09-02','2026-09-01','payment'),[narrow])
        with self.assertRaises(FileNotFoundError):
            hc.select_order_sources([obj(span='20260801-20260930',role='渠道下单')],'2026-09-02','2026-09-01','local')

    def test_new_without_matching_old_never_used_as_full(self):
        with self.assertRaises(FileNotFoundError):hc.select_order_sources([obj('procurementV2Excel')],'2026-09-02','2026-09-01','payment')
        old=obj();new=obj('procurementV2Excel')
        self.assertEqual(hc.select_order_sources([new,old],'2026-09-02','2026-09-01','payment'),[old,new])
        with self.assertRaises(FileNotFoundError):hc.select_order_sources([old,obj('procurementV2Excel',span='20260801-20260930')],'2026-09-02','2026-09-01','payment')

    def test_shortage_independent_daily_source_contract(self):
        objects=[dict(key=k,size=1,etag='a',last_modified=m) for k,m in [
            ('houerjia_scheduler_export/scheduler_daily_plan/202609/每日计划执行结果20260901.xlsx',1),
            ('env/prod/goods/全量门店货源_2026-09-01-early.xlsx',1),
            ('env/prod/goods/全量门店货源_2026-09-01-late.xlsx',2),
            ('env/prod/goods/全量门店货源_2026-09-02.xlsx',0),
            ('hej_master_item/202609/02/master.xlsx',1)]]
        t=hc.select_task_sources(objects,'shortage','2026-09-01','2026-09-02')
        self.assertEqual(t['supply_path'][0]['key'],'env/prod/goods/全量门店货源_2026-09-01-early.xlsx')
        self.assertEqual(len(t['plan_path']),1)

    def test_candidate_real_engine_isolated_and_idempotent(self):
        from app.procurement import calculate_procurement
        with TemporaryDirectory() as tmp:
            p=Path(tmp);formal=ResultStore(p/'formal.sqlite3')
            snapshot=(p/'formal.sqlite3').read_bytes()
            book(p/'web.xlsx',HEAD,[row()]);book(p/'local.xlsx',HEAD,[])
            book(p/'map.xlsx',['供应商名称','负责人','代号','合作状态'],[{'供应商名称':'甲','合作状态':'待核查'}],'合作商清单')
            inputs=dict(metric='procurement',business_date='2026-10-23',observation_date='2026-10-24',mapping_date='2026-11-03',mapping_path=str(p/'map.xlsx'),orders_path=str(p/'web.xlsx'),local_orders_path=str(p/'local.xlsx'),local_orders_date='2026-10-23')
            store=ResultStore(p/'candidate.sqlite3')
            rid=hc.save_candidate(store,inputs,p/'out',{'batch_id':'B','sources':[]},calculate_procurement)
            result=store.get_result('procurement','2026-10-23')
            self.assertEqual(result['data']['provenance']['result_kind'],'历史补算候选')
            self.assertEqual(result['data']['provenance']['p0_status'],'待清单')
            self.assertEqual(next(x['amount'] for x in result['data']['metrics'] if x['key']=='procurement'),'20')
            self.assertEqual(hc.save_candidate(store,inputs,p/'out',{'batch_id':'B','sources':[]},lambda *a,**k:self.fail('不得重算')),rid)
            self.assertEqual((p/'formal.sqlite3').read_bytes(),snapshot)

    def test_batch_identity_changes_on_sources_rules_p0(self):
        base={'sources':[obj()],'rules':'a','p0':None}
        for change in ({'rules':'b'},{'p0':'October'},{'sources':[obj(day='03')]}):
            self.assertNotEqual(hc.batch_identity(base),hc.batch_identity(base|change))

    def test_lock_and_protected_target(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp)
            with self.assertRaises(ValueError):hc.validate_target(p/'formal'/'child',p/'formal')
            with hc.batch_lock(p):
                with self.assertRaises(RuntimeError):
                    with hc.batch_lock(p):pass

    def test_cleanup_does_not_delete_shared_or_failed_integrity(self):
        from app.inputs import fingerprint
        with TemporaryDirectory() as tmp:
            p=Path(tmp);cache=p/'batch/sources/cache/A';cache.mkdir(parents=True)
            work=p/'work';work.mkdir()
            own=cache/'own.xlsx';own.write_bytes(b'abc')
            shared=p/'shared.xlsx';shared.write_bytes(b'shared')
            records=[fingerprint(own,'oss'),fingerprint(shared,'oss')]
            hc.cleanup_owned_inputs(records,p/'batch',work)
            self.assertFalse(own.exists());self.assertTrue(shared.exists())
            self.assertEqual(hc.read_json(work/'输入删除归档回执.json')[0]['sha256'],records[0]['sha256'])
            hc.cleanup_owned_inputs(records,p/'batch',work)
            self.assertEqual(len(hc.read_json(work/'输入删除归档回执.json')),1)

    def test_saved_candidate_rejects_missing_or_tampered_detail(self):
        from app.inputs import fingerprint
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/'detail';p.write_bytes(b'original')
            result={'data':{'provenance':{'result_kind':'历史补算候选','candidate_outputs':[fingerprint(p,'detail')]}}}
            hc.verify_saved_candidate(result)
            p.write_bytes(b'tampered')
            with self.assertRaises(ValueError):hc.verify_saved_candidate(result)

    @unittest.skipUnless(os.name=='nt','仅Windows目录联接回归')
    def test_junction_cache_rejected_before_any_cleanup(self):
        from app.inputs import fingerprint
        with TemporaryDirectory() as tmp:
            p=Path(tmp);formal=p/'formal';formal.mkdir()
            shared=formal/'shared.xlsx';shared.write_bytes(b'formal')
            folder=p/'batch';(folder/'sources').mkdir(parents=True)
            (folder/'work').mkdir()
            link=folder/'sources/cache'
            subprocess.run(['cmd','/c','mklink','/J',str(link),str(formal)],check=True,capture_output=True)
            try:
                with self.assertRaises(ValueError):
                    hc.cleanup_owned_inputs([fingerprint(link/'shared.xlsx','oss')],folder,folder/'work')
                self.assertTrue(shared.is_file())
                with self.assertRaises(ValueError):hc.run_batch(folder,formal)
                self.assertEqual(list(formal.iterdir()),[shared])
            finally:os.rmdir(link)

    @unittest.skipUnless(os.name=='nt','仅Windows目录联接回归')
    def test_prepare_and_json_writes_reject_junction_parents(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp);shared=p/'shared';shared.mkdir()
            link=p/'target'
            subprocess.run(['cmd','/c','mklink','/J',str(link),str(shared)],check=True,capture_output=True)
            try:
                with self.assertRaises(ValueError):hc.prepare_batch(p/'missing',p/'formal',link,p/'missing')
                with self.assertRaises(ValueError):hc.write_json(link/'状态.json',{})
                self.assertEqual(list(shared.iterdir()),[])
            finally:os.rmdir(link)

    def test_cleanup_preflights_all_owned_hashes_before_first_delete(self):
        from app.inputs import fingerprint
        with TemporaryDirectory() as tmp:
            p=Path(tmp);folder=p/'batch';cache=folder/'sources/cache';cache.mkdir(parents=True)
            work=folder/'work';work.mkdir()
            a=cache/'a.xlsx';b=cache/'b.xlsx';a.write_bytes(b'a');b.write_bytes(b'b')
            receipts=[fingerprint(a,'oss'),fingerprint(b,'oss')];b.write_bytes(b'changed')
            with self.assertRaises(ValueError):hc.cleanup_owned_inputs(receipts,folder,work)
            self.assertTrue(a.exists());self.assertTrue(b.exists())

    def test_resume_verifies_succeeded_outputs_without_recalculation(self):
        from app.inputs import fingerprint
        with TemporaryDirectory() as tmp:
            p=Path(tmp);formal=p/'formal';formal.mkdir();ResultStore(formal/'results.sqlite3')
            folder=p/'batch';folder.mkdir();detail=folder/'detail.parquet';detail.write_bytes(b'original')
            task=dict(metric='procurement',business_date='2026-10-23',observation_date='2026-10-24',sources={},status='ready')
            config=dict(formal_root=str(formal.resolve()),rules=fingerprint(detail,'rules'),srm_files=[],engine_files=[],p0=None,tasks=[task])
            # 规则需独立于结果，以便只检测输出损坏。
            rule=folder/'rules';rule.write_bytes(b'rules');config['rules']=fingerprint(rule,'rules')
            batch=hc.batch_identity(config)
            pro=dict(result_kind='历史补算候选',candidate_batch_id=batch,candidate_outputs=[fingerprint(detail,'detail')])
            store=ResultStore(folder/'候选.sqlite3');mapping=store.save_mapping({})
            rid=store.save_result('procurement','2026-10-23',dict(provenance=pro,metrics=[]),mapping,'test',pro)
            hc.write_json(folder/'批次配置.json',config)
            hc.write_json(folder/'状态.json',dict(batch_id=batch,tasks=[task|dict(status='succeeded',result_id=rid)]))
            state=hc.run_batch(folder,formal)
            self.assertEqual(state['tasks'][0]['status'],'succeeded')
            self.assertFalse((folder/'sources').exists())
            detail.unlink()
            state=hc.run_batch(folder,formal)
            self.assertEqual(state['tasks'][0]['status'],'needs_review')
            self.assertEqual(len(store.list_results()),1)
            detail.write_bytes(b'tampered')
            hc.write_json(folder/'状态.json',dict(batch_id=batch,tasks=[task|dict(status='succeeded',result_id=rid)]))
            state=hc.run_batch(folder,formal)
            self.assertEqual(state['tasks'][0]['status'],'needs_review')

    def test_formal_reader_sees_committed_wal_results_and_p0_readonly(self):
        with TemporaryDirectory() as tmp:
            formal=Path(tmp);db=formal/'results.sqlite3';store=ResultStore(db)
            keeper=sqlite3.connect(db)
            try:
                self.assertEqual(keeper.execute('PRAGMA journal_mode=WAL').fetchone()[0],'wal')
                keeper.execute('PRAGMA wal_autocheckpoint=0')
                keeper.execute('CREATE TABLE jobs(inputs TEXT)')
                mapping=formal/'map.xlsx';mapping.write_bytes(b'map')
                history=formal/'history.json';history.write_bytes(b'{}')
                inputs=dict(metric='shortage',business_date='2026-11-02',observation_date='2026-11-03',mapping_path=str(mapping),srm_history_path=str(history),mapping_date='2026-11-03')
                keeper.execute('INSERT INTO jobs VALUES (?)',(json.dumps(inputs),));keeper.commit()
                mid=store.save_mapping({})
                p0id=store.save_p0('2026-10',['123'],'source')
                store.save_result('shortage','2026-10-01',{},mid,'test',{})
                before=db.read_bytes();wal_before=Path(str(db)+'-wal').read_bytes()
                with hc.formal_reader(db) as reader:
                    self.assertEqual(reader.execute('SELECT count(*) FROM results').fetchone()[0],1)
                    with self.assertRaises(sqlite3.OperationalError):reader.execute("INSERT INTO jobs VALUES ('{}')")
                existing,p0,_=hc.formal_context(formal)
                self.assertIn(('shortage','2026-10-01'),existing)
                self.assertEqual(p0['id'],p0id)
                self.assertEqual(db.read_bytes(),before)
                self.assertEqual(Path(str(db)+'-wal').read_bytes(),wal_before)
            finally:keeper.close()

    def test_frozen_file_changed_by_engine_is_rejected_before_save(self):
        from app.inputs import fingerprint
        from app.procurement import calculate_procurement
        with TemporaryDirectory() as tmp:
            p=Path(tmp);frozen=p/'frozen';frozen.write_bytes(b'locked')
            config=dict(rules=fingerprint(frozen,'rules'),srm_files=[],engine_files=[])
            book(p/'web.xlsx',HEAD,[row()]);book(p/'local.xlsx',HEAD,[])
            book(p/'map.xlsx',['供应商名称'],[{'供应商名称':'甲'}],'合作商清单')
            inputs=dict(metric='procurement',business_date='2026-10-23',observation_date='2026-10-24',mapping_date='2026-11-03',mapping_path=str(p/'map.xlsx'),orders_path=str(p/'web.xlsx'),local_orders_path=str(p/'local.xlsx'),local_orders_date='2026-10-23')
            def changing_engine(*args,**kwargs):
                data=calculate_procurement(*args,**kwargs)
                frozen.write_bytes(b'changed')
                return data
            store=ResultStore(p/'candidate.sqlite3')
            with self.assertRaises(ValueError):
                hc.save_candidate(store,inputs,p/'out',{'batch_id':'B','sources':[]},changing_engine,before_save=lambda:hc.verify_config(config))
            self.assertEqual(store.list_results(),[])
            self.assertTrue((p/'web.xlsx').exists())

    def test_frozen_file_changed_between_tasks_stops_next_task_before_sources(self):
        from app.inputs import fingerprint
        with TemporaryDirectory() as tmp:
            p=Path(tmp);formal=p/'formal';formal.mkdir();ResultStore(formal/'results.sqlite3')
            folder=p/'batch';folder.mkdir();frozen=folder/'frozen';frozen.write_bytes(b'locked')
            tasks=[dict(metric='procurement',business_date=day,observation_date=obs,sources={'orders_path':[obj()]},status='ready') for day,obs in [('2026-10-23','2026-10-24'),('2026-10-24','2026-10-25')]]
            config=dict(formal_root=str(formal.resolve()),rules=fingerprint(frozen,'rules'),srm_files=[],engine_files=[],p0=None,tasks=tasks)
            batch=hc.batch_identity(config)
            store=ResultStore(folder/'候选.sqlite3');mapping=store.save_mapping({})
            pro=dict(result_kind='历史补算候选',candidate_batch_id=batch,candidate_outputs=[],candidate_evidence={'sources':[]})
            store.save_result('procurement','2026-10-23',dict(provenance=pro,metrics=[]),mapping,'test',pro)
            hc.write_json(folder/'批次配置.json',config);hc.write_json(folder/'状态.json',dict(batch_id=batch,tasks=tasks))
            original=hc.export_summary
            def change_after_first(*args):
                original(*args)
                frozen.write_bytes(b'changed')
            with patch.object(hc,'export_summary',side_effect=change_after_first):
                state=hc.run_batch(folder,formal,cleanup=False)
            self.assertEqual(state['tasks'][0]['status'],'succeeded')
            self.assertEqual(state['tasks'][1]['status'],'failed')
            self.assertEqual(state['tasks'][1]['error_type'],'ValueError')
            self.assertFalse((folder/'sources').exists())
            self.assertEqual(len(store.list_results()),1)

if __name__=='__main__':unittest.main()
