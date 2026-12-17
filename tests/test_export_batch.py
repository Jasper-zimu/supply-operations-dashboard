from openpyxl import load_workbook
import pyarrow as pa
import pyarrow.parquet as pq
from app.export import create_export


def test_batch_srm_daily_export_keeps_separate_batch_tree_and_saved_identity(tmp_path):
    detail=tmp_path/'batch.parquet'
    pq.write_table(pa.Table.from_pylist([
        dict(supplier='甲',owner='负责人',identity='partner',p0=True,sku='001'),
        dict(supplier='乙',owner='其他人',identity='link',p0=True,sku='002'),
    ]),detail)
    metrics=[dict(key=key,parent=parent,p0=flag,numerator=n,denominator=4,rate=n/4,dimension=dimension) for key,parent,flag,n,dimension in [
        ('partner','web',False,1,{}),('batch_partner','batch',False,2,{}),
        ('batch_partner_p0','batch_p0',True,1,{}),
        ('category:partner:起批异常:强凑过高','batch_partner',False,2,dict(category1='起批异常',category2='强凑过高',identity='partner')),
        ('batch_link','batch',False,1,{})]]
    result=dict(id='r',business_date='2026-10-22',mapping_version='m',rule_version='v',metric='shortage',data=dict(metrics=metrics,supplier_rows=[],details={'batch_shortage':str(detail)}))
    path=create_export(result,tmp_path,scope='srm_daily',daily_section='category')
    wb=load_workbook(path,read_only=True)
    rows=list(wb['指标汇总'].values);summary=[dict(zip(rows[0],r)) for r in rows[1:]]
    assert {r['key'] for r in summary}=={'partner','batch_partner','batch_partner_p0','category:partner:起批异常:强凑过高'}
    assert [r['parent'] for r in summary if r['key']=='batch_partner']==[None]
    rows=list(wb['起批异常明细'].values)
    assert {dict(zip(rows[0],r))['sku'] for r in rows[1:]}=={'001'}
    wb.close()
