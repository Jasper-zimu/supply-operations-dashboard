import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from openpyxl import Workbook
import pyarrow.parquet as pq
from app.timeliness import calculate_timeliness


class TimelinessTests(unittest.TestCase):
    def make_assessment_inputs(self, root, rows, *, include_collection=True):
        wb=Workbook();ws=wb.active;ws.title='供应商'
        ws.append(['供应商名称','代号','负责人']);ws.append(['甲','A','张'])
        wb.save(root/'mapping.xlsx')
        wb=Workbook();ws=wb.active
        headers=['mtSku','支付时间','采购渠道','支付状态','订单状态','发货时间','供应商名称','渠道订单编号','揽收时间','物流描述','物流单号','快递签收时间','门店收货时间']
        if not include_collection:headers.remove('揽收时间')
        ws.append(headers)
        for row in rows:
            values={'mtSku':'P','支付时间':'2026-10-20 10:00:00','采购渠道':'PDD','支付状态':'先款已支付','订单状态':'下单待发货','供应商名称':'甲',**row}
            ws.append([values.get(h,'') for h in headers])
        wb.save(root/'orders.xlsx')
        return dict(business_date='2026-10-20',observation_date='2026-10-23',mapping_date='2026-10-20',orders_path=str(root/'orders.xlsx'),mapping_path=str(root/'mapping.xlsx'))

    def test_assessment_uses_shipping_only_including_exact_48_hours(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            inputs=self.make_assessment_inputs(root,[
                {'渠道订单编号':'边界','发货时间':'2026-10-22 10:00:00','揽收时间':'2026-10-23 10:00:00'},
                {'渠道订单编号':'提前发货','发货时间':'2026-10-19 10:00:00'},
                {'渠道订单编号':'发货超时揽收及时','发货时间':'2026-10-22 10:00:01','揽收时间':'2026-10-21 10:00:00'},
                {'渠道订单编号':'缺发货有揽收','揽收时间':'2026-10-21 10:00:00','物流单号':'123','订单状态':'交易成功'},
                {'渠道订单编号':'无效发货','发货时间':'无法解析'},
            ])
            result=calculate_timeliness(inputs,root/'out',assessment=True,assessment_basis='shipping48h')
            metric=next(r for r in result['metrics'] if r['key']=='timeliness')
            self.assertEqual((metric['numerator'],metric['denominator']),(2,5))
            detail={r['渠道订单编号']:r for r in pq.read_table(result['details']['timeliness_orders']).to_pylist()}
            self.assertEqual({key:r['备注状态'] for key,r in detail.items()},{'边界':'准时发货','提前发货':'准时发货','发货超时揽收及时':'超时发货','缺发货有揽收':'延迟未发','无效发货':'延迟未发'})
            self.assertEqual(result['provenance']['engine_version'],'timeliness-assessment-20261112.1')
            self.assertIn('发货时间',result['provenance']['assessment_rule'])

    def test_assessment_failure_description_is_auxiliary_and_uses_shipping(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            inputs=self.make_assessment_inputs(root,[
                {'渠道订单编号':'及时失败提示','发货时间':'2026-10-21 10:00:00','揽收时间':'2026-10-23 10:00:00','物流描述':'揽收失败，请联系网点'},
                {'渠道订单编号':'超时失败提示','发货时间':'2026-10-22 10:00:01','揽收时间':'2026-10-21 10:00:00','物流描述':'揽收失败'},
            ])
            result=calculate_timeliness(inputs,root/'out',assessment=True,assessment_basis='shipping48h')
            metric=next(r for r in result['metrics'] if r['key']=='timeliness')
            self.assertEqual((metric['numerator'],metric['denominator']),(1,2))
            self.assertEqual(len(result['assessment_notes']),2)
            for note in result['assessment_notes']:
                self.assertFalse(note['blocking'])
                self.assertIn('按发货时间',note['处理说明'])

    def test_assessment_does_not_require_collection_column(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            inputs=self.make_assessment_inputs(root,[{'渠道订单编号':'及时发货','发货时间':'2026-10-20 11:00:00'}],include_collection=False)
            result=calculate_timeliness(inputs,root/'assessment',assessment=True,assessment_basis='shipping48h')
            metric=next(r for r in result['metrics'] if r['key']=='timeliness')
            self.assertEqual((metric['numerator'],metric['denominator']),(1,1))
            daily=calculate_timeliness(inputs,root/'daily',assessment_basis='legacy_daily')
            self.assertEqual(daily['provenance']['engine_version'],'timeliness-20261028.1')

    def test_assessment_preserves_filtering_business_key_and_earliest_shipping_selection(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            inputs=self.make_assessment_inputs(root,[
                {'渠道订单编号':'重复','订单状态':'交易取消','发货时间':'2026-10-20 10:00:00','揽收时间':'2026-10-20 11:00:00'},
                {'渠道订单编号':'重复','发货时间':'2026-10-20 11:00:00','揽收时间':'2026-10-23 10:00:00'},
                {'渠道订单编号':'重复','发货时间':'2026-10-20 12:00:00','揽收时间':'2026-10-20 13:00:00'},
                {'渠道订单编号':'重复','采购渠道':'1688','揽收时间':'2026-10-20 13:00:00'},
                {'渠道订单编号':'重复','mtSku':'Q','揽收时间':'2026-10-20 13:00:00'},
            ])
            result=calculate_timeliness(inputs,root/'out',assessment=True,assessment_basis='shipping48h')
            metric=next(r for r in result['metrics'] if r['key']=='timeliness')
            self.assertEqual((metric['numerator'],metric['denominator']),(1,3))
            self.assertEqual(result['provenance']['filter_counts']['订单状态排除'],1)
            self.assertEqual(result['provenance']['filter_counts']['重复副本行数'],1)
            selected=next(r for r in pq.read_table(result['details']['timeliness_orders']).to_pylist() if r['采购渠道']=='PDD' and r['mtSku']=='P')
            self.assertEqual(selected['发货时间'],'2026-10-20 11:00:00')
            self.assertIn('最早可解析发货',selected['选行依据'])

    def test_boundaries_filter_before_dedup_and_missing_p0(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            wb=Workbook();ws=wb.active;ws.title='供应商'
            ws.append(['供应商名称','代号','负责人']);ws.append(['甲','A','张'])
            wb.save(root/'mapping.xlsx')
            wb=Workbook();ws=wb.active
            ws.append(['mtSku','支付时间','采购渠道','支付状态','订单状态','发货时间','供应商名称','渠道订单编号','揽收时间','物流单号'])
            def row(key,ship='',collect='',status='下单待发货',channel=' pdd ',waybill=''):
                ws.append(['P','2026-10-20 10:00:00',channel,'先款已支付',status,ship,'甲',key,collect,waybill])
            row('1','2026-10-20 12:00:00',status='交易取消')
            row('1','2026-10-22 10:00:01')
            row('2','2026-10-22 10:00:00')
            row('3','2026-10-22 10:00:01','2026-10-22 10:00:00')
            row('4',collect='2026-10-22 10:00:01')
            row('5')
            row('6',waybill='123')
            row('7',status='')
            row('8',channel='本地线下')
            row('2','2026-10-23 10:00:00')
            row('3','2026-10-22 09:00:00')
            wb.save(root/'orders.xlsx')
            inputs=dict(business_date='2026-10-20',observation_date='2026-10-23',mapping_date='2026-10-20',orders_path=str(root/'orders.xlsx'),mapping_path=str(root/'mapping.xlsx'))
            result=calculate_timeliness(inputs,root/'out',['P'],assessment_basis='legacy_daily')
            metrics={r['key']:r for r in result['metrics']}
            self.assertEqual((metrics['timeliness']['numerator'],metrics['timeliness']['denominator']),(3,6))
            self.assertEqual(metrics['timeliness_p0']['denominator'],6)
            self.assertEqual(result['provenance']['filter_counts']['订单状态排除'],2)
            self.assertEqual(result['provenance']['reference_time'],'2026-10-23 23:59:59')
            self.assertEqual(pq.read_table(result['details']['timeliness_orders']).num_rows,6)
            self.assertTrue(result['provenance']['engine_sources'][0]['sha256'])
            self.assertEqual(result['provenance']['filter_counts']['重复副本行数'],2)
            detail=pq.read_table(result['details']['timeliness_orders']).to_pylist()
            self.assertEqual(next(r for r in detail if r['渠道订单编号']=='3')['发货时间'],'2026-10-22 09:00:00')
            self.assertEqual(sum(r['denominator'] for r in result['supplier_rows'] if not r['p0']),6)
            inputs['p0_month']='2026-09'
            with self.assertRaisesRegex(ValueError,'P0月份'):calculate_timeliness(inputs,root/'badmonth')
            inputs.pop('p0_month')
            missing=calculate_timeliness(inputs,root/'missing',assessment_basis='legacy_daily')
            self.assertIsNone(next(r for r in missing['metrics'] if r['key']=='timeliness_p0')['numerator'])
            inputs['observation_date']='2026-10-22'
            with self.assertRaisesRegex(ValueError,'观察'):calculate_timeliness(inputs,root/'bad')


if __name__=='__main__':unittest.main()
