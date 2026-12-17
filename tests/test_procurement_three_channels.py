from io import BytesIO
from contextlib import closing
from openpyxl import load_workbook
from tests.test_api import client
from tests.test_presentation import seed
from tests.test_detail_exports import wait
import pyarrow as pa
import pyarrow.parquet as pq


def test_procurement_export_has_three_channels_and_local_filter(tmp_path):
    money = lambda k, v: dict(key=k, label=k, p0=False, unit='money', amount=v, rate=None)
    with client(tmp_path) as c:
        seed(c.app.state.store, 'procurement', [money('procurement', '100'), money('web', '80'),
            money('partner', '60'), money('link', '5'), money('pending', '15'), money('local', '20')])
        route = '/api/presentation-export?start=2026-10-28&end=2026-10-28&view=daily&p0=exclude'
        response = c.get(route + '&channel=local')
        assert response.status_code == 200
        with closing(load_workbook(BytesIO(response.content), read_only=True, data_only=True)) as workbook:
            rows = list(workbook['日数据趋势'].values)[1:]
            assert len(rows) == 1 and rows[0][1] == '地采 · 整体' and rows[0][-1] == 20
        response = c.get(route + '&channel=all')
        assert response.status_code == 200
        with closing(load_workbook(BytesIO(response.content), read_only=True, data_only=True)) as workbook:
            rows = [r for r in workbook['日数据趋势'].values if r[0] == '采购净金额']
            assert {r[1]: r[-1] for r in rows} == {'集采商 · 整体': 60, '网采链接 · 整体': 20, '地采 · 整体': 20}


def test_procurement_detail_export_preserves_local_and_filters_only_procurement(tmp_path):
    from app.detail_exports import matched
    file=tmp_path/'procurement.parquet'
    # 地采供应商可能也有集采身份，采购渠道仍应优先决定这笔记录归地采。
    records=[dict(identity='partner',channel='web',amount='60',sku='A',p0=False),
             dict(identity='pending',channel='web',amount='20',sku='B',p0=False),
             dict(identity='partner',channel='local',amount='20',sku='C',p0=False)]
    pq.write_table(pa.Table.from_pylist(records),file)
    with client(tmp_path/'db') as c:
        seed(c.app.state.store,'procurement',details={'procurement':str(file)})
        for channel,expected in [('all',['集采商','网采链接','地采']),('local',['地采'])]:
            options=dict(mode='single',metric='procurement',start='2026-10-28',end='2026-10-28',
                         view='daily',channel=channel,p0='all',fields='common')
            response=c.post('/api/detail-exports',json=options)
            assert response.status_code==200
            job=wait(c,response.json()['id']);assert job['status']=='succeeded',job
            response=c.get('/api/detail-exports/'+job['id']+'/download')
            with closing(load_workbook(BytesIO(response.content),read_only=True,data_only=True)) as workbook:
                values=list(workbook['采购明细'].values);rows=[dict(zip(values[0],r)) for r in values[1:]]
                assert [r['展示分类'] for r in rows]==expected
                assert sum(float(r['净金额']) for r in rows)==(100 if channel=='all' else 20)
        options=dict(view='daily',channel='local',p0='all',owner='',query='',section='core')
        assert not matched({'identity':'partner','采购渠道':'本地线下'},'timeliness_orders',options)
        assert not matched({'identity':'partner','采购渠道':'本地线下'},'local_shortage',options)
