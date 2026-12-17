from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from openpyxl import Workbook
from app.procurement import calculate_procurement

HEAD=['采购渠道','渠道订单编号','mtSku','支付时间','发货时间','供应商名称','支付状态','订单状态','订单商品实际补货数','采购成本/元','退款单号','退款时间','退款数量','退款状态','退款金额/元']
def book(path,headers,rows,sheet='订单'):
    w=Workbook();s=w.active;s.title=sheet;s.append(headers)
    for r in rows:s.append([r.get(c,'') for c in headers])
    w.save(path)
def row(order='1',sku='A',**kw):
    r=dict(zip(HEAD,['1688',order,sku,'2026-10-23 12:00:00','','甲','先款已支付','退款中','2','10','','','','','']));r.update(kw);return r
class ProcurementTests(unittest.TestCase):
    def run_case(self,web,local=()):
        t=TemporaryDirectory();self.addCleanup(t.cleanup);p=Path(t.name)
        book(p/'web.xlsx',HEAD,web);book(p/'渠道下单时间订单详情20261023-20261023.xlsx',HEAD,local)
        book(p/'map.xlsx',['供应商名称','负责人','代号','合作状态'],[{'供应商名称':'甲','负责人':'乙','代号':'J','合作状态':'合作中'}],'合作商清单')
        return calculate_procurement(dict(business_date='2026-10-23',observation_date='2026-10-24',orders_path=p/'web.xlsx',local_orders_path=p/'渠道下单时间订单详情20261023-20261023.xlsx',mapping_path=p/'map.xlsx',mapping_date='2026-10-23'),p/'out',p0_skus=['A'])
    def test_copy_union_cross_sku_negative_and_local_rows(self):
        refund={'退款单号':'R','退款时间':'2026-10-24','退款数量':'1','退款状态':'退款成功','退款金额/元':'25'}
        r=self.run_case([row(),row(**refund),row(order='2',**refund),row(order='3',订单状态='退款失败'),row(order='4',订单状态='交易取消')],[row(采购渠道='xianxia',订单状态='下单待发货'),row(采购渠道='xianxia',订单状态='下单待发货')])
        m={x['key']:x for x in r['metrics']}
        self.assertEqual(m['procurement']['amount'],'50');self.assertEqual(m['web']['amount'],'10');self.assertEqual(m['local']['amount'],'40')
        self.assertEqual(m['procurement']['unit'],'money');self.assertIsNone(m['procurement']['rate'])
        self.assertEqual(r['provenance']['counts']['negative_net'],2)
    def test_conflicting_refund_is_exception_not_arbitrary(self):
        refund={'退款单号':'R','退款时间':'2026-10-24','退款数量':'1','退款状态':'退款成功','退款金额/元':'1'}
        r=self.run_case([row(**refund),row(**(refund|{'退款金额/元':'2'}))])
        self.assertEqual(r['provenance']['counts']['conflict'],1)
        self.assertEqual(next(m for m in r['metrics'] if m['key']=='procurement')['amount'],'0')
if __name__=='__main__':unittest.main()

class ProcurementBoundaryTests(ProcurementTests):
    def test_local_channel_alias_counts_only_on_channel_order_source(self):
        alias = {'采购渠道': ' 本地线下 ', '订单状态': '下单待发货'}
        result = self.run_case(
            [row(), row(order='web-copy', **alias)],
            [row(order='old', 采购渠道='xianxia', 订单状态='未款已发货'),
             row(order='new', **alias),
             row(order='cancelled', **(alias | {'订单状态': '手动取消订单'})),
             row(order='web', 采购渠道='1688', 订单状态='下单待发货')],
        )
        amounts = {m['key']: m['amount'] for m in result['metrics']}
        self.assertEqual(amounts['local'], '40')
        self.assertEqual(amounts['local_p0'], '40')
        self.assertEqual(amounts['web'], '20')
        self.assertEqual(amounts['procurement'], '60')

    def test_cross_sku_same_refund_no_not_globally_deduplicated(self):
        f={'退款单号':'R','退款时间':'2026-10-24','退款数量':'1','退款状态':'退款成功','退款金额/元':'1'}
        r=self.run_case([row(sku='A',**f),row(sku='B',**f)])
        self.assertEqual(next(m for m in r['metrics'] if m['key']=='procurement')['amount'],'38')
    def test_failed_refund_and_full_cancel(self):
        r=self.run_case([row(退款单号='R',退款时间='2026-10-24',退款数量='1',退款状态='退款失败',**{'退款金额/元':'19'}),row(order='2',订单状态='整单全额退款')])
        self.assertEqual(next(m for m in r['metrics'] if m['key']=='procurement')['amount'],'20')
    def test_copy_amount_conflict_and_misaligned_refund_quarantined(self):
        r=self.run_case([row(),row(**{'采购成本/元':'11'}),row(order='2',退款单号='R\nS',退款状态='退款成功',**{'退款金额/元':'1'})])
        self.assertEqual(r['provenance']['counts']['conflict'],2)
        self.assertEqual(next(m for m in r['metrics'] if m['key']=='procurement')['amount'],'0')

class ProcurementZeroP0Tests(ProcurementTests):
    def test_provided_p0_seeds_supplier_and_owner_real_zero(self):
        result=self.run_case([row(sku='B')])
        for key in ('supplier_rows','owner_rows'):
            overall=[x for x in result[key] if not x['p0']]
            flagged=[x for x in result[key] if x['p0']]
            self.assertEqual(len(flagged),len(overall))
            self.assertEqual(flagged[0]['amount'],'0')
            self.assertIsNone(flagged[0]['rate'])
            self.assertIsNone(flagged[0]['numerator'])
            self.assertIsNone(flagged[0]['denominator'])

class ProcurementHeaderTests(unittest.TestCase):
    def test_missing_required_web_headers_fails_instead_of_zero(self):
        for field in ('支付时间','支付状态','渠道订单编号','供应商名称'):
            with self.subTest(field=field), TemporaryDirectory() as tmp:
                p=Path(tmp)
                book(p/'web.xlsx',[x for x in HEAD if x!=field],[row()])
                book(p/'渠道下单时间订单详情20261023-20261023.xlsx',HEAD,[])
                book(p/'map.xlsx',['供应商名称'],[{'供应商名称':'甲'}],'合作商清单')
                inputs=dict(business_date='2026-10-23',observation_date='2026-10-24',mapping_date='2026-10-23',mapping_path=p/'map.xlsx',orders_path=p/'web.xlsx',local_orders_path=p/'渠道下单时间订单详情20261023-20261023.xlsx')
                with self.assertRaises(ValueError):calculate_procurement(inputs,p/'out')
