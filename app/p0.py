"""P0原始工作簿校验。严格保留文本编号，禁止猜测已丢失精度的编号。"""
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from uuid import uuid4
from zipfile import ZipFile, BadZipFile
from openpyxl import load_workbook

HEADER_RANK = {name:rank for rank,names in enumerate((('牵牛花sku','商品sku编码','商品sku编号'),('商品sku','sku编码','skuid','sku'),('商品编码','商品编号'))) for name in names}


def preview_workbook(content: bytes, month: str, filename: str, directory: Path):
    if not re.fullmatch(r'\d{4}-\d{2}', month): raise ValueError('月份应为YYYY-MM')
    date.fromisoformat(month+'-01')
    if Path(filename).suffix.lower() != '.xlsx': raise ValueError('仅支持无宏的.xlsx工作簿')
    if len(content) > 32 * 1024 * 1024: raise ValueError('P0文件超过32MB限制')
    try:
        with ZipFile(BytesIO(content)) as z:
            if sum(i.file_size for i in z.infolist()) > 128*1024*1024: raise ValueError('工作簿解压大小超过限制')
            if any('vbaproject' in n.lower() for n in z.namelist()): raise ValueError('不支持包含宏的工作簿')
            if z.testzip(): raise ValueError('工作簿校验失败，文件已损坏')
        wb = load_workbook(BytesIO(content),read_only=True,data_only=False,keep_links=False)
    except (BadZipFile, KeyError, OSError) as e:
        raise ValueError('无法读取有效Excel工作簿') from e
    codes=[]; selected=None; selected_column=None
    try:
        explicit=[ws for ws in wb.worksheets if re.search(r'p0',ws.title,re.I)]
        if len(explicit)>1: raise ValueError('多个工作表名称包含P0，请只保留待导入的P0清单')
        for ws in (explicit or wb.worksheets):
            rows=ws.iter_rows()
            header=None
            for _ in range(20):
                row=next(rows,None)
                if row is None: break
                ranked=[(HEADER_RANK[name],i) for i,c in enumerate(row) if (name:=str(c.value or '').strip().lower().replace(' ','')) in HEADER_RANK]
                hits=[i for rank,i in ranked if rank==min(r for r,_ in ranked)] if ranked else []
                if hits:
                    if len(hits)>1: raise ValueError('同一工作表出现多个SKU列，请明确保留一列')
                    header=hits[0]; break
            if header is None: continue
            if selected is not None: raise ValueError('多个工作表含SKU列，请仅保留待导入清单')
            selected=ws.title; selected_column=header+1
            for row in rows:
                c=row[header] if len(row)>header else None
                if c is None or c.value is None or str(c.value).strip()=='': continue
                value=c.value
                if c.data_type=='f': raise ValueError(f'第{c.row}行SKU为公式，请提供原始文本编号')
                if isinstance(value,int) and not isinstance(value,bool) and 0<=value<=999999999999999:
                    value=str(value)
                if not isinstance(value,str) or not re.fullmatch(r'[0-9]+',value.strip()):
                    raise ValueError(f'第{c.row}行SKU不是可靠数字文本；长编号必须使用文本，不能含科学计数法或小数')
                codes.append(value.strip())
                if len(codes)>500000: raise ValueError('P0名单行数超过50万限制')
    finally: wb.close()
    if selected is None: raise ValueError('未找到SKU编码列，请使用“商品SKU编码”表头')
    if not codes: raise ValueError('P0名单为空')
    unique=list(dict.fromkeys(codes)); identity=uuid4().hex
    result={'preview_id':identity,'month':month,'filename':Path(filename).name,'sheet':selected,'sku_column':str(selected_column),
            'raw_count':len(codes),'unique_count':len(unique),'duplicate_count':len(codes)-len(unique),
            'sample':unique[:20],'source_hash':sha256(content).hexdigest()}
    directory.mkdir(parents=True,exist_ok=True)
    (directory/(identity+'.xlsx')).write_bytes(content)
    (directory/(identity+'.json')).write_text(json.dumps({**result,'skus':unique},ensure_ascii=False),encoding='utf-8')
    return result


def commit_preview(store, directory, preview_id):
    if not re.fullmatch('[a-f0-9]{32}',str(preview_id)): raise ValueError('预览不存在，请重新上传')
    path=directory/(preview_id+'.json')
    if not path.is_file(): raise ValueError('预览不存在，请重新上传')
    data=json.loads(path.read_text(encoding='utf-8'))
    if data.get('committed'): return data['committed']
    original=directory/(preview_id+'.xlsx')
    if sha256(original.read_bytes()).hexdigest()!=data['source_hash']: raise ValueError('预览原文件已变化，请重新上传')
    identity=store.save_p0(data['month'],data['skus'],data['source_hash'])
    result={'id':identity,'month':data['month'],'count':len(data['skus'])}
    data['committed']=result
    path.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')
    return result
