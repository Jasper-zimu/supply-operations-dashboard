import importlib,json,hashlib
from datetime import date,timedelta
from pathlib import Path
import pytest
from tests.test_shortage import book

def module():return importlib.import_module('app.monthly_shortage')

def inputs(folder,business='2026-10-01',plan=None,supply=None):
    folder.mkdir(parents=True,exist_ok=True)
    paths={k:str(folder/(k+'.xlsx')) for k in ('plan','master','supply','rules')}
    book(paths['master'],{'主档':[['SKU编码','SKU商品标签'],['1',''],['2',''],['3',''],['4','组合']]})
    rules=[['库存不足','链接异常','库存不足'],['sku信息不存在','链接异常','sku不存在'],['查询为空','链接异常','查询为空'],['起批量不为1','起批异常','起批量不为1'],['强凑过高','起批异常','强凑过高']]+[[f'占位{i}','其他','其他'] for i in range(13)]
    book(paths['rules'],{'关键词':[['关键词','一级分类','二级分类']]+rules})
    book(paths['plan'],{'计划':[['牵牛花sku','供应商名称','供应来源','门店编码','计划状态说明']]+(plan or [])})
    book(paths['supply'],{'上线门店货源':[['牵牛花sku','供应商名称','采购spu','采购sku','供应来源','门店名称']]+(supply or [])})
    return dict(business_date=business,snapshot_date=(date.fromisoformat(business)+timedelta(days=1)).isoformat(),
                p0_version='p0-test',rules_sha256=hashlib.sha256(Path(paths['rules']).read_bytes()).hexdigest(),**{k+'_path':v for k,v in paths.items()})

def snapshot(folder):
    path=folder/'cohort.json';path.write_text(json.dumps({'id':'frozen-seven','snapshot_date':'2026-11-07','cohort':[{'supplier_no':'XNS-1','supplier_name':'甲主体','owner':'月负责人'}],
      'aliases':{'甲店':'XNS-1','乙店':'XNS-1'}},ensure_ascii=False),encoding='utf-8');return path

def test_neutral_facts_separate_merchant_batch_and_daily_shortage(tmp_path):
    m=module();a=inputs(tmp_path/'a',plan=[['1','甲店','1688','店1','库存不足'],['1','甲店','1688','店2','起批量不为1'],['2','甲店','1688','店1','强凑过高'],['3','甲店','1688','店1','查询为空'],['4','甲店','1688','店1','库存不足']],
       supply=[['1','甲店','p','s','1688','店1'],['1','乙店','p','s','1688','店2'],['2','甲店','p','s','1688','店1'],['3','甲店','p','s','1688','店1'],['4','甲店','p','s','1688','店1']])
    r=m.prepare_day(a,tmp_path/'day.sqlite3',p0_skus=['1'])
    assert r['counts']=={'supply':4,'shortage':2,'batch':2,'merchant':1}
    assert r['mapping_applied'] is False
    assert m.prepare_day(a,tmp_path/'day.sqlite3',p0_skus=['1'])['reused'] is True

def test_full_month_alias_union_then_sum_days_and_not_average_daily_rates(tmp_path):
    m=module();facts=[]
    for i in range(31):
        b=f'2026-10-{i+1:02d}'
        supply=([['1','甲店','p','s','1688','店1'],['1','乙店','p','s','1688','店2']] if i==0 else [['1','甲店','p','s','1688','店1'],['2','甲店','p','s','1688','店1'],['3','甲店','p','s','1688','店1']] if i==1 else [])
        plan=[['1','甲店','1688','店1','库存不足']] if i<2 else []
        a=inputs(tmp_path/f'in{i}',b,plan=plan,supply=supply)
        facts.append(str(tmp_path/f'day{i}.sqlite3'));m.prepare_day(a,facts[-1],p0_skus=['1'])
    r=m.summarize_month('2026-10',facts,snapshot(tmp_path),today='2026-11-07')
    assert r['complete'] and not r['can_publish'] and not r['points_posted']
    row=next(x for x in r['supplier_rows'] if not x['p0'])
    assert row['numerator']==2 and row['denominator']==4 and row['rate']==.5
    assert row['merchant_numerator']==2 and row['merchant_rate']==.5
    assert row['owner']=='月负责人' and row['supplier_no']=='XNS-1'
    assert len(r['daily_contributions'])==31

def test_missing_days_dont_become_a_complete_month_and_do_not_read_bad_cohort(tmp_path):
    m=module();a=inputs(tmp_path/'a');p=tmp_path/'day.sqlite3';m.prepare_day(a,p,p0_skus=None)
    r=m.summarize_month('2026-10',[p],snapshot(tmp_path),today='2026-11-07')
    assert not r['complete'] and not r['supplier_rows'] and len(r['missing_days'])==30

def test_rule_change_and_invalid_snapshot_do_not_overwrite_existing_facts(tmp_path):
    m=module();a=inputs(tmp_path/'a');p=tmp_path/'day.sqlite3';m.prepare_day(a,p,p0_skus=None);before=p.read_bytes()
    a['rules_sha256']='bad'
    with pytest.raises(ValueError,match='规则'):m.prepare_day(a,p,p0_skus=None)
    assert before==p.read_bytes()
    a['snapshot_date']='2026-10-03'
    with pytest.raises(ValueError,match='次日'):m.prepare_day(a,tmp_path/'bad.sqlite3',p0_skus=None)
    assert not (tmp_path/'bad.sqlite3').exists()

def test_month_cannot_use_pre_seventh_day_supplier_snapshot(tmp_path):
    m=module();cohort=snapshot(tmp_path);p=json.loads(cohort.read_text(encoding='utf-8'));p['snapshot_date']='2026-11-02';cohort.write_text(json.dumps(p),encoding='utf-8')
    with pytest.raises(ValueError,match='名单'):m.summarize_month('2026-10',[],cohort,today='2026-11-07')

def test_supply_keeps_original_four_field_first_row_dedup_before_channel(tmp_path):
    m=module();a=inputs(tmp_path/'a',supply=[['1','甲店','p','s','本地线下','店1'],['1','甲店','p','s','1688','店2'],['2','甲店','p','s','1688','店1']])
    r=m.prepare_day(a,tmp_path/'day.sqlite3',p0_skus=None)
    assert r['counts']['supply']==1

def test_no_eligible_cohort_is_not_a_successful_month(tmp_path):
    m=module();p=snapshot(tmp_path);r=json.loads(p.read_text(encoding='utf-8'));r['cohort']=[];p.write_text(json.dumps(r),encoding='utf-8')
    with pytest.raises(ValueError,match='名单'):m.summarize_month('2026-10',[],p,today='2026-11-07')

def test_existing_saved_details_can_be_reused_without_rereading_original_xlsx(tmp_path,monkeypatch):
    from app.shortage import calculate_shortage,load_rules
    from app.storage import encode
    from app.inputs import fingerprint
    from openpyxl import load_workbook
    m=module();a=inputs(tmp_path/'a',plan=[['1','甲店','1688','店1','库存不足']],supply=[['1','甲店','p','s','1688','店1']])
    w=load_workbook(a['rules_path']);s=w.create_sheet('供应商映射');s.append(['供应商名称','所属供应商编码','负责人']);s.append(['甲店','XNS-1','原负责人']);w.save(a['rules_path']);w.close()
    a['rules_sha256']=fingerprint(a['rules_path'],'rules')['sha256']
    data=calculate_shortage({**a,'mapping_date':'2026-10-02'},tmp_path/'saved',p0_skus=['1'])
    expected={f['role']:f for f in data['provenance']['files'] if f['role'] in ('plan','master','supply')}
    rule_hash=hashlib.sha256(encode(load_rules(a['rules_path'])).encode()).hexdigest()
    result=dict(id='saved-approved',metric='shortage',business_date='2026-10-01',p0_version='p0-oct',data=data)
    monkeypatch.setattr(m,'iter_rows',lambda *args,**kwargs: (_ for _ in ()).throw(AssertionError('不能重读原Excel')))
    r=m.prepare_from_saved(result,tmp_path/'reused.sqlite3',expected,rule_hash,'p0-oct',p0_skus=['1'])
    assert r['source_result_id']=='saved-approved' and r['counts']['merchant']==1
    assert m.prepare_from_saved(result,tmp_path/'bad.sqlite3',expected,rule_hash,'wrong-p0') is None
    assert not (tmp_path/'bad.sqlite3').exists()
    original_source=next(x for x in data['provenance']['engine_sources'] if Path(x['path']).name=='shortage.py')
    original_source['sha256']='bad-engine'
    assert m.prepare_from_saved(result,tmp_path/'bad-engine.sqlite3',expected,rule_hash,'p0-oct',p0_skus=['1']) is None

def test_sidecar_publish_failure_does_not_prevent_recovery(tmp_path,monkeypatch):
    m=module();a=inputs(tmp_path/'a');target=tmp_path/'day.sqlite3'
    original=Path.replace
    def fail_receipt(self,destination):
        if str(destination).endswith('.receipt.json'):raise OSError('模拟侧车发布失败')
        return original(self,destination)
    monkeypatch.setattr(Path,'replace',fail_receipt)
    with pytest.raises(OSError):m.prepare_day(a,target,p0_skus=None)
    monkeypatch.setattr(Path,'replace',original)
    assert m.prepare_day(a,target,p0_skus=None)['reused']

def test_stale_lock_from_dead_process_is_recoverable(tmp_path):
    m=module();a=inputs(tmp_path/'a');target=tmp_path/'day.sqlite3'
    Path(str(target)+'.lock').touch()
    assert m.prepare_day(a,target,p0_skus=None)['counts']['supply']==0

def test_mixed_p0_contents_same_version_cannot_form_complete_month(tmp_path):
    m=module();a=inputs(tmp_path/'a');paths=[]
    for i in range(31):
        b=f'2026-10-{i+1:02d}';p=tmp_path/f'd{i}.sqlite3';paths.append(p)
        m.prepare_day({**a,'business_date':b,'snapshot_date':(date.fromisoformat(b)+timedelta(days=1)).isoformat()},p,p0_skus=['1'] if i==0 else ['2'])
    with pytest.raises(ValueError,match='P0'):m.summarize_month('2026-10',paths,snapshot(tmp_path),today='2026-11-07')
