"""XLSX逐行XML读取：只提取请求列，shared strings使用磁盘及紧凑偏移索引。"""
from array import array
from functools import lru_cache
import mmap
from pathlib import PurePosixPath
import re
import tempfile
from zipfile import ZipFile
from lxml import etree

NS='{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
REL='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
IDENTIFIERS={'牵牛花sku','SKU编码','SKU','采购spu','采购sku','门店编码','牵牛花门店编码','渠道订单编号','mtSku','采购计划id'}


class WorkbookRows:
    def __init__(self,path):
        self.zip=ZipFile(path); self.tmp=None; self.mm=None; self.offsets=array('Q')
        if 'xl/sharedStrings.xml' in self.zip.namelist():
            self.tmp=tempfile.TemporaryFile()
            with self.zip.open('xl/sharedStrings.xml') as stream:
                for _,el in etree.iterparse(stream,events=('end',),tag=NS+'si'):
                    self.offsets.append(self.tmp.tell())
                    self.tmp.write(''.join(el.itertext()) .encode('utf-8'))
                    el.clear()
                    while el.getprevious() is not None: del el.getparent()[0]
            self.offsets.append(self.tmp.tell()); self.tmp.flush()
            if self.tmp.tell(): self.mm=mmap.mmap(self.tmp.fileno(),0,access=mmap.ACCESS_READ)
        self.string=lru_cache(maxsize=65536)(self._string)
        rels=etree.fromstring(self.zip.read('xl/_rels/workbook.xml.rels'))
        targets={x.get('Id'):x.get('Target') for x in rels}
        workbook=etree.fromstring(self.zip.read('xl/workbook.xml'))
        self.sheets=[]
        for el in workbook.iter(NS+'sheet'):
            target=targets[el.get(REL+'id')]
            filename=target.lstrip('/') if target.startswith('/') else str(PurePosixPath('xl')/target)
            self.sheets.append((el.get('name'),filename))

    def _string(self,index):
        return self.mm[self.offsets[index]:self.offsets[index+1]].decode('utf-8') if self.mm else ''

    def close(self):
        self.string.cache_clear()
        if self.mm: self.mm.close()
        if self.tmp: self.tmp.close()
        self.zip.close()

    def __enter__(self): return self
    def __exit__(self,*_): self.close()

    def rows(self,required=(),optional=(),sheets=None,skip=(),first=False):
        found=False
        for name,filename in self.sheets:
            if (sheets is not None and name not in sheets) or any(x in name for x in skip): continue
            headers=None; indexes={}
            with self.zip.open(filename) as stream:
                for _,row in etree.iterparse(stream,events=('end',),tag=NS+'row'):
                    if headers is None:
                        headers={re.sub('[0-9]','',c.get('r','')):self.cell(c) for c in row}
                        if not set(required).issubset(headers.values()):
                            row.clear(); break
                        found=True
                        indexes={idx:col for idx,col in headers.items() if col in set(required)|set(optional)}
                    else:
                        values={col:'' for col in indexes.values()}
                        for c in row:
                            idx=re.sub('[0-9]','',c.get('r',''))
                            if idx in indexes:
                                col=indexes[idx]; value=self.cell(c)
                                if col in IDENTIFIERS and c.get('t') not in ('s','inlineStr','str') and value:
                                    try:
                                        if abs(float(value))>=10**15: raise ValueError(f'{name}第{row.get("r")}行{col}为超15位数值，无法保证编码精度')
                                    except ValueError as ex:
                                        if '无法保证' in str(ex): raise
                                values[col]=value
                        values['_source_sheet']=name; values['_source_row']=int(row.get('r'))
                        yield values
                    row.clear()
                    while row.getprevious() is not None: del row.getparent()[0]
            if found and first: break
        if not found: raise ValueError(f'工作簿缺少可用Sheet或字段：{list(required)}')

    def cell(self,c):
        kind=c.get('t')
        if kind=='inlineStr': return ''.join(c.itertext()).strip()
        el=c.find(NS+'v')
        value=el.text if el is not None and el.text else ''
        if kind=='s': return self.string(int(value)).strip() if value else ''
        return value.strip()


def iter_rows(path,**kwargs):
    from .source_files import read_manifest,iter_merged_rows
    if read_manifest(path):
        yield from iter_merged_rows(path,**kwargs)
        return
    with WorkbookRows(path) as wb: yield from wb.rows(**kwargs)
