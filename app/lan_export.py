"""内网下载仅从公开快照生成，不复制包含原单与本机路径的私有工作簿。"""
from datetime import datetime
from io import BytesIO
from zipfile import ZipFile,BadZipFile
from xml.etree import ElementTree
import xlsxwriter

POLICY='public-assessment-fields-20261112.1'


def validate_workbook(content):
    try:
        with ZipFile(BytesIO(content)) as archive:
            required={'[Content_Types].xml','_rels/.rels','xl/workbook.xml','xl/worksheets/sheet1.xml'}
            if not required<=set(archive.namelist()) or sum(i.file_size for i in archive.infolist())>32*1024*1024 or archive.testzip():raise ValueError('内网参考工作簿不完整')
            for name in required:ElementTree.fromstring(archive.read(name))
    except (BadZipFile,ElementTree.ParseError,KeyError,OSError) as exc:raise ValueError('内网参考工作簿不完整') from exc


def build_public_workbook(assessment):
    output=BytesIO()
    with xlsxwriter.Workbook(output,{'in_memory':True,'strings_to_formulas':False,'strings_to_urls':False,'strings_to_numbers':False}) as wb:
        wb.set_properties({'title':'月度考核与罚款参考','created':datetime(2000,1,1)})
        sheet=wb.add_worksheet('月度考核参考');header=wb.add_format({'bold':True,'bg_color':'#234766','font_color':'white','text_wrap':True});money=wb.add_format({'num_format':'#,##0.00'});rate=wb.add_format({'num_format':'0.00%'});text=wb.add_format({'num_format':'@'})
        labels=['集采商编号','集采商名称','负责人','采购净金额','缺品率','48H发货准时率','商责退款率','第1期负反馈分','第2期负反馈分','第3期负反馈分','第4期负反馈分','反馈扣分','反馈奖励分','缺品基础扣分','迟发基础扣分','售后基础扣分','缺品参考罚款','迟发参考罚款','售后参考罚款','反馈参考罚款','参考总金额','人工罚款','红线罚款']
        sheet.write_row(0,0,labels,header);sheet.set_row(0,36);sheet.set_column(0,0,25,text);sheet.set_column(1,1,42);sheet.set_column(2,22,20);sheet.freeze_panes(1,2)
        for index,row in enumerate(assessment.get('rows',[]),1):
            scores=row.get('feedback_scores') or [];fines=row.get('fines') or {}
            values=[row.get(k) for k in ['supplier_no','supplier','owner','procurement','shortage_rate','timely_rate','refund_rate']]+[(scores[i] if i<len(scores) else None) for i in range(4)]+[row.get(k) for k in ['feedback_deduction','feedback_reward','shortage_base','late_base','refund_base']]+[fines.get(k) for k in ['shortage','timeliness','refund','feedback','total']]+[row.get('manual_fine'),row.get('redline_fine')]
            for column,value in enumerate(values):
                if value is None:continue
                if column<3:sheet.write_string(index,column,str(value),text if column==0 else None)
                else:sheet.write_number(index,column,float(value),rate if 4<=column<=6 else money)
        sheet.autofilter(0,0,len(assessment.get('rows',[])),len(labels)-1)
        notes=wb.add_worksheet('口径说明');notes.set_column(0,0,24);notes.set_column(1,1,95)
        for index,pair in enumerate([('月份',assessment.get('month')),('结果性质','罚款参考金额，不代表应缴或年度积分余额'),('发货标准','支付后48小时内发货，揽收仅辅助'),('名单日期',assessment.get('cohort_date')),('订单观察日',assessment.get('order_observation')),('核算供应商数',assessment.get('supplier_count')),('参考金额合计',assessment.get('total_fines')),('说明','考核指标标准已生效；其他待确认条款不阻断指标计算。内网表仅含公开指标，不含原单、原声或本机来源路径。')]):notes.write_row(index,0,pair)
    content=output.getvalue();validate_workbook(content);return content
