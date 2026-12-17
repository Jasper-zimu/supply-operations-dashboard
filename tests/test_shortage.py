from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from openpyxl import Workbook
from app.shortage import calculate_shortage


def book(path, sheets):
    wb=Workbook(); wb.remove(wb.active)
    for name, rows in sheets.items():
        ws=wb.create_sheet(name)
        for row in rows: ws.append(row)
    wb.save(path)


class ShortageFixture:
    def setUp(self):
        self.temp=TemporaryDirectory(); self.root=Path(self.temp.name)
        self.inputs=dict(business_date='2026-10-22',snapshot_date='2026-10-23',mapping_date='2026-10-22')
        for role in ['plan','master','supply','rules']:
            self.inputs[role+'_path']=str(self.root/(role+'.xlsx'))
        book(self.inputs['master_path'],{'主档':[['SKU编码','SKU商品标签'],['1',''],['2',''],['3',''],['4',''],['5','组合'],['6','']]})
        book(self.inputs['rules_path'],{'关键词':[['关键词','一级分类','二级分类'],['优先','链接','失效'],['异常','集采','下架']], '合作商清单':[['供应商名称','负责人','代号'],['甲','负责人甲','A']]})
        book(self.inputs['plan_path'],{'计划':[['牵牛花sku','供应商名称','供应来源','门店编码','计划状态说明'],['1','甲','1688','店甲','异常'],['1','未知','PDD','店甲','优先异常'],['6','甲','1688','店乙','异常'],['5','甲','1688','店乙','异常'],['2','甲','1688','店乙','大于单品SKU阈值sku【3】异常']]})
        book(self.inputs['supply_path'],{'上线门店货源':[['牵牛花sku','供应商名称','采购spu','采购sku','供应来源','门店名称'],['1','甲','p','s','1688','店甲'],['1','甲','p','s','','店甲'],['2','乙','p','s','本地线下','店甲'],['3','乙','p','s','产地直发','店甲'],['4','乙','p','s','其他线上','店乙']], '未上线门店货源':[['随意'],['不计算']]})

    def tearDown(self): self.temp.cleanup()
    def run_engine(self,p0=None): return calculate_shortage(self.inputs,self.root/'out',p0_skus=p0)
    def metrics(self,r): return {m['key']:m for m in r['metrics']}


class ShortageTests(ShortageFixture,unittest.TestCase):
    def test_raw_local_conflict_and_store_ratio(self):
        r=self.run_engine(['1','5','6']); m=self.metrics(r)
        self.assertEqual((m['local']['numerator'],m['local']['denominator']),(1,3))
        self.assertEqual(m['local_store']['rate'],.25)
        self.assertEqual(m['local_store_shortage_count_p0']['rate'],.5)
        self.assertEqual(m['web_p0']['numerator'],2)
        self.assertEqual(m['web_p0']['denominator'],1)
        self.assertEqual(m['web_p0']['rate'],2)
        self.assertEqual(m['partner']['numerator'],1)
        self.assertEqual(m['pending']['numerator'],1)
        self.assertEqual(m['link']['numerator'],0)
        import polars as pl
        rows=pl.read_parquet(r['details']['web_shortage']).to_dicts()
        self.assertEqual({x['_source_row'] for x in rows},{3,4})
        self.assertTrue(all(Path(v).is_absolute() for v in r['details'].values()))
        self.assertEqual(r['mapping']['status'],'恢复候选，待核查')

    def test_zero_denominator_and_missing_p0(self):
        m=self.metrics(self.run_engine())
        self.assertIsNone(m['link']['rate'])
        self.assertIsNone(m['web_p0']['rate'])
        self.assertIsNone(m['web_p0']['numerator'])

    def test_known_p0_without_facts_keeps_zero_counts_for_each_owner_and_supplier(self):
        from app.shortage import reaggregate_identity
        original=self.run_engine(['不存在的SKU'])
        revised=reaggregate_identity(original,self.inputs,self.root/'revision')
        for result in (original,revised):
            for key in ('owner_rows','supplier_rows'):
                rows=[r for r in result[key] if r['p0']]
                self.assertTrue(rows)
                self.assertTrue(all((r['numerator'],r['denominator'],r['rate'])==(0,0,None) for r in rows))
        self.assertFalse(any(r['p0'] for r in self.run_engine()['owner_rows']))

    def test_dates_must_match_next_day(self):
        self.inputs['snapshot_date']='2026-10-24'
        with self.assertRaisesRegex(ValueError,'次日'): self.run_engine()

    def test_explicit_p0_month_cannot_drift(self):
        self.inputs['p0_month']='2026-11'
        with self.assertRaisesRegex(ValueError,'月份'): self.run_engine(['1'])


class ActualLayoutTests(ShortageFixture,unittest.TestCase):
    def test_checklist_rule_and_mapping_sheet_names(self):
        book(self.inputs['rules_path'],{'货源异常分类关键词对应表（新）':[['关键词','一级分类','二级分类'],['优先','链接','失效'],['异常','集采','下架']], '头部商清单':[['供应商名称','负责人','代号','所属供应商编码'],['甲','负责人甲','A','s1']]})
        r=self.run_engine(['1'])
        self.assertEqual(r['mapping']['suppliers']['甲']['owner'],'负责人甲')
        self.assertEqual(self.metrics(r)['pending']['numerator'],2)
        self.assertEqual(self.metrics(r)['local_store']['unit'],'rate')
        self.assertEqual(self.metrics(r)['local_store_shortage_count']['unit'],'count')

class ReaderTests(unittest.TestCase):
    def test_shared_strings_sparse_cells_and_identifiers(self):
        from zipfile import ZipFile, ZIP_DEFLATED
        from app.xlsx_reader import iter_rows
        with TemporaryDirectory() as folder:
            path=Path(folder)/'shared.xlsx'
            book(path,{'样本':[['SKU','名称'],['00123','甲']]})
            with ZipFile(path) as z: files={n:z.read(n) for n in z.namelist()}
            files['xl/sharedStrings.xml']=b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>00123</t></si><si><t>SKU</t></si><si><r><t>A</t></r><r><t>B</t></r></si></sst>'
            files['xl/worksheets/sheet1.xml']=b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>1</v></c></row><row r="2"><c r="A2" t="s"><v>0</v></c><c r="Z2" t="s"><v>2</v></c></row></sheetData></worksheet>'
            with ZipFile(path,'w',ZIP_DEFLATED) as z:
                for n,v in files.items():z.writestr(n,v)
            rows=list(iter_rows(path,required=['SKU']))
            self.assertEqual(rows[0]['SKU'],'00123')
            self.assertEqual(rows[0]['_source_row'],2)

    def test_srm_intraday_change_is_pending(self):
        from app.shortage import apply_srm
        import json
        with TemporaryDirectory() as folder:
            p=Path(folder)/'srm.json'
            records=[dict(supplier_no='A',supplier_name='甲',version=i,valid_from=a,valid_to=b,cooperation_status=s,deleted=0) for i,a,b,s in [(1,'2026-10-01 00:00:00','2026-10-22 12:00:00',2),(2,'2026-10-22 12:00:00',None,3)]]
            p.write_text(json.dumps({'tables':{'srm_supplier_history':records}}),encoding='utf-8')
            mapping={'suppliers':{'甲':dict(supplier='甲',owner='负责人甲',supplier_no='A',identity='partner')}}
            apply_srm(mapping,p,'2026-10-22')
            self.assertEqual(mapping['suppliers']['甲']['identity'],'pending')
            self.assertEqual(mapping['suppliers']['甲']['owner'],'负责人甲')

    def test_srm_non_ka_stable_partner_is_included(self):
        from app.shortage import apply_srm
        import json
        with TemporaryDirectory() as folder:
            p=Path(folder)/'srm.json'
            p.write_text(json.dumps({'tables':{'srm_supplier_history':[dict(supplier_no='A',supplier_name='甲',version=1,valid_from='2026-10-01 00:00:00',valid_to=None,cooperation_status=2,deleted=0)]}}),encoding='utf-8')
            mapping={'suppliers':{}}
            apply_srm(mapping,p,'2026-10-22')
            self.assertEqual(mapping['suppliers']['甲']['identity'],'partner')
            self.assertEqual(mapping['suppliers']['甲']['owner'],'待匹配')

class InputDateTests(ShortageFixture,unittest.TestCase):
    def test_detected_future_supply_filename_is_rejected(self):
        newer=self.root/'全量门店货源_2026-10-24.xlsx'
        Path(self.inputs['supply_path']).rename(newer);self.inputs['supply_path']=str(newer)
        with self.assertRaisesRegex(ValueError,'文件日期'):self.run_engine()


class MappingIdentityTests(ShortageFixture,unittest.TestCase):
    def test_name_conflict_pending_and_candidates_retained(self):
        from app.shortage import load_mapping
        book(self.inputs['rules_path'],{'合作商清单':[['供应商名称','负责人','代号','合作状态'],['甲','负责人甲','A','合作中'],['甲','负责人乙','B','非合作商']]})
        m=load_mapping(self.inputs['rules_path'],'2026-10-22')['suppliers']['甲']
        self.assertEqual(m['identity'],'pending');self.assertEqual(m['owner'],'待匹配');self.assertEqual(m['code'],'')
        self.assertEqual(len(m['candidates']),2)

    def test_supplier_code_joins_shops_and_p0_parents(self):
        book(self.inputs['rules_path'],{'关键词':[['关键词','一级分类','二级分类'],['异常','一','二']],'合作商清单':[['供应商名称','负责人','代号'],['甲一','负责人甲','A'],['甲二','负责人甲','A']]})
        book(self.inputs['plan_path'],{'计划':[['牵牛花sku','供应商名称','供应来源','门店名称','计划状态说明'],['1','甲一','1688','门店甲','异常'],['1','甲二','1688','门店乙','异常']]})
        book(self.inputs['supply_path'],{'货源':[['牵牛花sku','供应商名称','采购spu','采购sku','供应来源','门店名称'],['1','甲一','p','s','1688','门店甲'],['1','甲二','p','s','1688','门店乙']]})
        r=self.run_engine(['1']); rows=[x for x in r['supplier_rows'] if not x['p0']]
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['supplier'],'A');self.assertEqual(rows[0]['numerator'],1)
        self.assertEqual(self.metrics(r)['web_p0']['parent'],'total_p0')
        self.assertEqual(self.metrics(r)['local_store_shortage_count']['level'],4)

class ReaggregateTests(ShortageFixture,unittest.TestCase):
    def test_identity_revision_preserves_channel_and_store_counts(self):
        from app.shortage import reaggregate_identity
        original=self.run_engine(['1'])
        revised=reaggregate_identity(original,self.inputs,self.root/'revision')
        for key in ('total','web','local','local_store','local_store_shortage_count_p0'):
            self.assertEqual(self.metrics(original)[key]['numerator'],self.metrics(revised)[key]['numerator'])
            self.assertEqual(self.metrics(original)[key]['denominator'],self.metrics(revised)[key]['denominator'])
        self.assertNotEqual(original['details']['web_supply'],revised['details']['web_supply'])
        self.assertEqual(original['supplier_rows'],revised['supplier_rows'])

class SrmAliasTests(unittest.TestCase):
    def test_same_srm_number_applies_to_all_shop_aliases(self):
        from app.shortage import apply_srm
        import json
        with TemporaryDirectory() as folder:
            p=Path(folder)/'srm.json';p.write_text(json.dumps({'tables':{'srm_supplier_history':[dict(supplier_no='X',supplier_name='甲公司',version=1,valid_from='2026-10-01 00:00:00',valid_to=None,cooperation_status=2,deleted=0)]}}),encoding='utf-8')
            mapping={'suppliers':{name:dict(supplier=name,code='A',supplier_no='X',owner='甲',identity='pending') for name in ('店铺一','店铺二')}}
            apply_srm(mapping,p,'2026-10-22')
            self.assertEqual({v['identity'] for v in mapping['suppliers'].values()},{'partner'})
            self.assertTrue(all(v.get('srm_evidence') for v in mapping['suppliers'].values()))


class CanonicalConflictTests(unittest.TestCase):
    def test_code_alias_identity_conflict_is_pending(self):
        from app.shortage import load_mapping
        with TemporaryDirectory() as folder:
            p=Path(folder)/'map.xlsx'
            book(p,{'合作商清单':[['供应商名称','负责人','代号','合作状态'],['甲店','甲','A','合作中'],['乙店','甲','A','非合作商']]})
            mapping=load_mapping(p,'2026-10-22')
            self.assertEqual({x['identity'] for x in mapping['suppliers'].values()},{'pending'})


class SrmLegalNameTests(unittest.TestCase):
    def test_legal_supplier_name_alias_keeps_same_verified_identity(self):
        from app.shortage import apply_srm
        import json
        with TemporaryDirectory() as folder:
            p=Path(folder)/'srm.json';p.write_text(json.dumps({'tables':{'srm_supplier_history':[dict(supplier_no='X',supplier_name='甲公司',version=1,valid_from='2026-10-01 00:00:00',valid_to=None,cooperation_status=2,deleted=0)]}}),encoding='utf-8')
            mapping={'suppliers':{'店铺':dict(supplier='店铺',code='A',supplier_no='X',owner='负责人',identity='pending')}}
            apply_srm(mapping,p,'2026-10-22')
            self.assertIn('甲公司',mapping['suppliers']);self.assertEqual(mapping['suppliers']['甲公司']['identity'],'partner');self.assertEqual(mapping['suppliers']['甲公司']['code'],'甲公司')

class SrmIdentityRegressionTests(unittest.TestCase):
    def apply(self, records, mapping=None):
        import json
        from app.shortage import apply_srm
        with TemporaryDirectory() as folder:
            p=Path(folder)/'srm.json'
            p.write_text(json.dumps({'tables':{'srm_supplier_history':records}}),encoding='utf-8')
            mapping=mapping or {'suppliers':{}}
            apply_srm(mapping,p,'2026-10-22')
            return mapping['suppliers']

    def record(self, number, name, owner, deleted=0):
        return dict(supplier_id=int(number),supplier_no='XNS-'+number,supplier_name=name,responsible_person=owner,deleted=deleted,cooperation_status=2,version=1,valid_from='2026-10-01 00:00:00',valid_to=None)

    def test_missing_head_row_uses_same_historical_srm_owner_and_display_name(self):
        m=self.apply([self.record('665','余姚市宏成塑化科技有限公司','刘思彤')])
        row=m['余姚市宏成塑化科技有限公司']
        self.assertEqual(row['owner'],'刘思彤')
        self.assertEqual(row['code'],'余姚市宏成塑化科技有限公司')

    def test_deleted_predecessor_cannot_steal_same_name_successor_evidence(self):
        m=self.apply([self.record('206','伟逸','朱月琴',1),self.record('656','伟逸','陈传悦')])
        self.assertEqual(m['伟逸']['supplier_no'],'XNS-656')
        self.assertEqual(m['伟逸']['owner'],'陈传悦')
        self.assertEqual(m['伟逸']['identity'],'partner')

    def test_explicit_deleted_shop_cannot_pollute_live_same_name_supplier(self):
        mapping={'suppliers':{
            '旧店':dict(supplier='旧店',code='伟逸',supplier_no='XNS-206',owner='朱月琴',identity='pending'),
            '新店':dict(supplier='新店',code='伟逸',supplier_no='XNS-656',owner='陈传悦',identity='pending')}}
        m=self.apply([self.record('206','伟逸','朱月琴',1),self.record('656','伟逸','陈传悦')],mapping)
        self.assertEqual(m['新店']['identity'],'partner')
        self.assertEqual(m['新店']['owner'],'陈传悦')
        self.assertEqual(m['伟逸']['supplier_no'],'XNS-656')
        self.assertEqual(m['伟逸']['identity'],'partner')
        self.assertEqual(m['旧店']['identity'],'pending')

    def test_two_live_srm_numbers_same_name_remain_pending(self):
        m=self.apply([self.record('206','伟逸','朱月琴'),self.record('656','伟逸','陈传悦')])
        self.assertEqual(m['伟逸']['identity'],'pending')
        self.assertEqual(m['伟逸']['owner'],'待匹配')

    def test_historical_intraday_owner_conflict_is_not_hidden_by_checklist(self):
        a=self.record('665','宏成','甲');a['valid_to']='2026-10-22 12:00:00'
        b=self.record('665','宏成','乙');b.update(version=2,valid_from=a['valid_to'])
        m=self.apply([a,b],{'suppliers':{'宏成':dict(supplier='宏成',code='宏成',supplier_no='XNS-665',owner='甲',identity='pending')}})
        self.assertEqual(m['宏成']['owner'],'待匹配')

    def test_numeric_owner_is_not_displayed_as_person_without_matching_evidence(self):
        m=self.apply([self.record('665','宏成','123456789')])
        self.assertEqual(m['宏成']['owner'],'待匹配')

if __name__=='__main__': unittest.main()

class BatchShortageTests(ShortageFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        book(self.inputs['rules_path'],{'关键词':[['关键词','一级分类','二级分类'],['强凑','起批异常','强凑过高'],['起批','起批异常','起批量不为1'],['断货','货源异常','失效']], '合作商清单':[['供应商名称','负责人','代号','合作状态'],['甲','负责人甲','A','合作中'],['乙','负责人乙','B','非合作商']]})
        book(self.inputs['plan_path'],{'计划':[['牵牛花sku','供应商名称','供应来源','门店编码','计划状态说明'],['1','甲','1688','店甲','强凑'],['1','甲','1688','店甲','断货'],['1','甲','1688','店甲','起批'],['2','乙','pdd','店甲','起批'],['2','甲','1688','店乙','起批'],['3','未知','1688','店甲','起批'],['4','甲','本地线下','店甲','起批'],['6','甲','1688','店甲','大于单品SKU阈值sku【2】起批']]})
        book(self.inputs['supply_path'],{'上线门店货源':[['牵牛花sku','供应商名称','采购spu','采购sku','供应来源','门店名称'],['1','甲','p','s','1688','店甲'],['2','甲','p','s','1688','店甲'],['2','乙','p','s','pdd','店甲'],['3','未知','p','s','1688','店甲'],['4','乙','p','s','','店甲']]})

    def test_batch_is_separate_before_winner_and_keeps_denominators_and_local(self):
        import pyarrow.parquet as pq
        r=self.run_engine(['1','2']);m=self.metrics(r)
        for key, counts in {'web':(1,3),'partner':(1,2),'total':(2,4),'local':(1,1),'batch':(3,3),'batch_partner':(2,2),'batch_link':(1,1),'batch_pending':(1,1),'batch_p0':(2,2),'batch_partner_p0':(2,2)}.items():
            self.assertEqual((m[key]['numerator'],m[key]['denominator']),counts,key)
        self.assertEqual(m['category:partner:起批异常:强凑过高']['parent'],'batch_partner')
        self.assertEqual(m['category:partner:起批异常:起批量不为1_p0']['parent'],'batch_partner_p0')
        self.assertEqual(m['category:partner:起批异常:起批量不为1']['numerator'],2)
        self.assertEqual(m['category:partner:货源异常:失效']['parent'],'partner')
        self.assertEqual({x['牵牛花sku'] for x in pq.read_table(r['details']['web_shortage']).to_pylist()},{'1'})
        self.assertEqual({x['牵牛花sku'] for x in pq.read_table(r['details']['batch_shortage']).to_pylist()},{'1','2','3'})
        self.assertEqual([(x['numerator'],x['denominator']) for x in r['supplier_rows'] if not x['p0']],[(1,2)])
        self.assertEqual([(x['numerator'],x['denominator']) for x in r['owner_rows'] if not x['p0']],[(1,2)])

    def test_batch_p0_missing_and_revision_reassigns_batch_without_polluting_shortage(self):
        from app.shortage import reaggregate_identity
        r=self.run_engine();m=self.metrics(r)
        self.assertIsNone(m['batch_p0']['numerator'])
        book(self.inputs['rules_path'],{'关键词':[['关键词','一级分类','二级分类'],['断货','货源异常','失效']], '合作商清单':[['供应商名称','负责人','代号','合作状态'],['甲','负责人甲','A','合作中'],['乙','负责人甲','A','合作中'],['未知','负责人甲','A','合作中']]})
        revised=reaggregate_identity(r,self.inputs,self.root/'revision');metrics=self.metrics(revised)
        self.assertEqual((metrics['batch_partner']['numerator'],metrics['batch_partner']['denominator']),(3,3))
        self.assertEqual(metrics['batch_link']['numerator'],0)
        self.assertEqual(metrics['partner']['numerator'],1)
        self.assertEqual(revised['supplier_rows'][0]['numerator'],1)
        self.assertIsNone(metrics['batch_partner_p0']['numerator'])
        self.assertEqual(metrics['category:partner:起批异常:起批量不为1']['parent'],'batch_partner')
