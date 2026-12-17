"""外部最终评分及原声示例的整期不可变版本；不重算分数、不推定考核名单。"""
from datetime import date,timedelta
from hashlib import sha256
from io import BytesIO
import json,re
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile,BadZipFile
from decimal import Decimal
from openpyxl import load_workbook
from .storage import encode,now
from .automation import shanghai_clock


def period_options(start,end,kind):
    if kind not in ('period','month'):raise ValueError('评分类型必须为周期评分或完整月评分')
    if any(not isinstance(v,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',v) for v in (start,end)):
        raise ValueError('评分起止日期须使用完整YYYY-MM-DD，避免同周期产生不同版本键')
    a=date.fromisoformat(start);b=date.fromisoformat(end)
    if a>b or (b-a).days>366:raise ValueError('评分起止日期无效或超过一年')
    if b>shanghai_clock().date():raise ValueError('评分周期尚未结束，不能作为最终评分导入')
    if kind=='month' and (a.day!=1 or (b+timedelta(days=1)).day!=1 or a.strftime('%Y-%m')!=b.strftime('%Y-%m')):raise ValueError('完整月评分必须覆盖同一自然月首日至末日')
    return dict(start=start,end=end,kind=kind,usable_week=kind=='period' and a.weekday()==0 and (b-a).days==6)


def check_period(text,start,end):
    text=str(text or '').strip().replace('—','-').replace('–','-').replace('~','-').replace('至','-').replace(' ','')
    full=re.fullmatch(r'(20\d{2})[./-](\d{1,2})[./-](\d{1,2})-(20\d{2})[./-](\d{1,2})[./-](\d{1,2})',text)
    short=re.fullmatch(r'(\d{1,2})[./](\d{1,2})-(?:(\d{1,2})[./])?(\d{1,2})',text)
    compact=re.fullmatch(r'(\d{2})(\d{2})-(\d{2})(\d{2})',text)
    a=date.fromisoformat(start);b=date.fromisoformat(end)
    try:
        if full:x=date(*map(int,full.groups()[:3]));y=date(*map(int,full.groups()[3:]))
        elif short:x=date(a.year,int(short[1]),int(short[2]));y=date(b.year,int(short[3] or short[1]),int(short[4]))
        elif compact:x=date(a.year,*map(int,compact.groups()[:2]));y=date(b.year,*map(int,compact.groups()[2:]))
        else:raise ValueError('周期格式无法确定')
    except ValueError:raise ValueError('表内周期无法识别，请使用10.1-10.11或完整年份日期')
    if (x,y)!=(a,b):raise ValueError(f'表内周期{text}与所选完整起止日期不一致')


def cell_text(cell):
    value=cell.value
    if value is None:return None
    if hasattr(value,'isoformat'):return value.isoformat()
    return str(value)


def sheet_period_matches(sheet,header_row,period_column,start,end):
    """用实际行周期选择工作表；同表混期拒绝，不从表名或A1范围猜测。"""
    matched=False;other=False;has_rows=False
    for row in sheet.iter_rows(min_row=header_row+1,values_only=True):
        if all(v is None or str(v).strip()=='' for v in row):continue
        has_rows=True
        try:check_period(row[period_column] if period_column<len(row) else None,start,end)
        except ValueError:other=True
        else:matched=True
    if matched and other:raise ValueError('同一工作表混有不同周期，不能部分截取后发布')
    return matched if has_rows else None


def parse_workbook(content,start,end,kind,filename):
    options=period_options(start,end,kind)
    if Path(filename).suffix.lower()!='.xlsx' or len(content)>32*1024**2:raise ValueError('评分文件须为不超过32MB的.xlsx')
    try:
        with ZipFile(BytesIO(content)) as z:
            if sum(i.file_size for i in z.infolist())>128*1024**2 or any('vbaproject' in n.lower() for n in z.namelist()):raise ValueError('工作簿解压体积过大或含宏')
            if z.testzip():raise ValueError('评分工作簿已损坏')
        wb=load_workbook(BytesIO(content),read_only=True,data_only=False,keep_links=False)
    except (BadZipFile,KeyError,OSError) as e:raise ValueError('无法读取评分Excel') from e
    scores=[];examples=[];score_headers=[];example_headers=[];seen=set();selected_sheets=[];empty_examples=[];recognized_scores=0
    try:
        for sheet in wb:
            sheet.reset_dimensions()  # 部分在线表格导出将真实范围错误标为A1。
            iterator=sheet.iter_rows();headers=None;role=None
            for header_index in range(1,21):
                row=next(iterator,None)
                if row is None:break
                candidate=[str(c.value or '').strip() for c in row]
                if {'考核周期','供应商代号','最终得分'}<=set(candidate):role='scores'
                elif {'周期','供应商代号','商品名称','SPU','反馈内容'}<=set(candidate):role='examples'
                else:continue
                nonempty=[h for h in candidate if h]
                if len(nonempty)!=len(set(nonempty)):raise ValueError('评分表头有重名列')
                headers=candidate;break
            if headers is None:continue
            if role=='scores':recognized_scores+=1
            period_column=headers.index('考核周期' if role=='scores' else '周期')
            selected=sheet_period_matches(sheet,header_index,period_column,start,end)
            if selected is None:
                if role=='examples':empty_examples.append((sheet.title,[h for h in headers if h]))
                continue
            if not selected:continue
            selected_sheets.append(sheet.title)
            if role=='scores':
                if score_headers:raise ValueError('同一周期存在多个评分工作表，不能自动选一张或合并')
                score_headers=[h for h in headers if h]
            else:
                if example_headers:raise ValueError('存在多个原声工作表，请明确本期原声示例')
                example_headers=[h for h in headers if h]
            for row in iterator:
                if all(c.value is None or str(c.value).strip()=='' for c in row):continue
                if any(c.value not in (None,'') and (i>=len(headers) or not headers[i]) for i,c in enumerate(row)):raise ValueError('空表头列存在数据，无法完整保存字段')
                cells={h:row[i] for i,h in enumerate(headers) if h and i<len(row)}
                raw={h:cell_text(c) for h,c in cells.items()};code=str(raw.get('供应商代号') or '').strip()
                if not code:raise ValueError(f'{sheet.title}第{row[0].row}行缺少供应商代号')
                check_period(raw.get('考核周期' if role=='scores' else '周期'),start,end)
                record=dict(code=code,raw=raw,source_sheet=sheet.title,source_row=row[0].row)
                if role=='scores':
                    if code in seen:raise ValueError('同一周期供应商代号重复，不能自动平均或选一条')
                    seen.add(code);cell=cells['最终得分']
                    if cell.data_type=='f' or cell.value is None or isinstance(cell.value,bool):raise ValueError('最终得分须为已固化的0—5分数值，不能缺失或使用公式')
                    try:score=Decimal(str(cell.value))
                    except Exception:raise ValueError('最终得分不是有效数值')
                    if not score.is_finite() or not 0<=score<=5:raise ValueError('最终得分须在0—5分之间')
                    record['score']=str(score);scores.append(record)
                else:
                    spu=cells.get('SPU')
                    if spu and spu.value is not None:
                        if spu.data_type=='f' or isinstance(spu.value,(int,float)) and (isinstance(spu.value,bool) or abs(spu.value)>=10**15 or not float(spu.value).is_integer()):raise ValueError('原声SPU为公式、非整数或超15位数值，无法保证编码精度')
                    examples.append(record)
    finally:wb.close()
    if not scores:raise ValueError('未读取到本期有效评分，不能将空文件视为整期满分')
    if not example_headers and len(empty_examples)==1 and recognized_scores==1:
        name,example_headers=empty_examples[0];selected_sheets.append(name)
    if not example_headers:raise ValueError('缺少原模板的原声示例工作表；无示例时请保留表头')
    if any(r['code'] not in seen for r in examples):raise ValueError('原声示例存在无法关联本期评分的供应商代号')
    return dict(**options,filename=Path(filename).name,source_hash=sha256(content).hexdigest(),score_count=len(scores),example_count=len(examples),
                score_headers=score_headers,example_headers=example_headers,selected_sheets=selected_sheets,scores=scores,examples=examples)


class FeedbackStore:
    def __init__(self,store,directory):
        self.store=store;self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True)
        with store.connect() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS feedback_versions(id TEXT PRIMARY KEY,preview_id TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL,start TEXT NOT NULL,end TEXT NOT NULL,revision INTEGER NOT NULL,filename TEXT NOT NULL,
                source_hash TEXT NOT NULL,source_path TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,
                UNIQUE(kind,start,end,revision))''')
            for op in ('UPDATE','DELETE'):c.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_feedback_{op} BEFORE {op} ON feedback_versions BEGIN SELECT RAISE(ABORT,'评分历史版本不可修改'); END")

    def preview(self,content,start,end,kind,filename):
        data=parse_workbook(content,start,end,kind,filename);identity=uuid4().hex
        (self.directory/(identity+'.xlsx')).write_bytes(content)
        meta={k:v for k,v in data.items() if k not in ('scores','examples')};meta['preview_id']=identity
        (self.directory/(identity+'.json')).write_text(encode(meta),encoding='utf-8')
        return {**meta,'sample':data['scores'][:10],'notice':'评分按原始供应商代号保存；考核范围及SRM归属需有正式依据，未核定名单不补默认分。原声仅为示例。'}

    def commit(self,preview_id):
        if not re.fullmatch('[0-9a-f]{32}',str(preview_id)):raise ValueError('评分预览编号无效')
        with self.store.connect() as c:
            existing=c.execute('SELECT id FROM feedback_versions WHERE preview_id=?',(preview_id,)).fetchone()
        if existing:return self.get(existing['id'],full=False)
        meta_path=self.directory/(preview_id+'.json');source=self.directory/(preview_id+'.xlsx')
        if not meta_path.is_file() or not source.is_file():raise ValueError('评分预览不存在')
        meta=json.loads(meta_path.read_text(encoding='utf-8'));content=source.read_bytes()
        if sha256(content).hexdigest()!=meta['source_hash']:raise ValueError('评分原文件已变化，请重新预览')
        data=parse_workbook(content,meta['start'],meta['end'],meta['kind'],meta['filename']);identity=uuid4().hex
        locked=self.directory/'versions'/(identity+'.xlsx');locked.parent.mkdir(exist_ok=True);locked.write_bytes(content)
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT id FROM feedback_versions WHERE preview_id=?',(preview_id,)).fetchone()
            if old:identity=old['id']
            else:
                rev=c.execute('SELECT COALESCE(MAX(revision),0)+1 FROM feedback_versions WHERE kind=? AND start=? AND end=?',(data['kind'],data['start'],data['end'])).fetchone()[0]
                c.execute('INSERT INTO feedback_versions VALUES (?,?,?,?,?,?,?,?,?,?,?)',(identity,preview_id,data['kind'],data['start'],data['end'],rev,data['filename'],data['source_hash'],str(locked.resolve()),encode(data),now()))
        return self.get(identity,full=False)

    def get(self,identity,full=True):
        with self.store.connect() as c:r=c.execute('SELECT * FROM feedback_versions WHERE id=?',(identity,)).fetchone()
        if not r:raise ValueError('评分版本不存在')
        result=dict(r);data=json.loads(result.pop('payload'))
        result.update({k:data[k] for k in ('score_count','example_count','usable_week')})
        if full:result['data']=data
        return result

    def versions(self):
        with self.store.connect() as c:rows=c.execute('SELECT id FROM feedback_versions ORDER BY created_at DESC,rowid DESC').fetchall()
        return [self.get(r['id'],False) for r in rows]

    def latest(self,kind,start,end):
        with self.store.connect() as c:r=c.execute('SELECT id FROM feedback_versions WHERE kind=? AND start=? AND end=? ORDER BY revision DESC LIMIT 1',(kind,start,end)).fetchone()
        return self.get(r['id']) if r else None

    def lookup(self,identity,code,eligible=False):
        if not identity:return dict(score=None,source='待导入')
        v=self.get(identity);r=next((r for r in v['data']['scores'] if r['code']==code),None)
        if r:return dict(score=r['score'],source='实际导入',version=identity)
        if not eligible:return dict(score=None,source='待核查考核范围',version=identity)
        return dict(score='5',source='本期成功导入且正式考核名单内未提供评分，默认满分',version=identity)

    def export(self,identity):
        import xlsxwriter
        v=self.get(identity);path=self.directory/(uuid4().hex+'.xlsx');data=v['data']
        with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as w:
            for name,key,headers in [('供应商评分','scores',data['score_headers']),('原声示例','examples',data['example_headers'])]:
                s=w.add_worksheet(name);fields=headers+['来源工作表','来源行号'];s.write_row(0,0,fields)
                for i,r in enumerate(data[key],1):s.write_row(i,0,[r['raw'].get(h) for h in headers]+[r['source_sheet'],r['source_row']])
                s.freeze_panes(1,0);s.autofilter(0,0,len(data[key]),len(fields)-1);s.set_column(0,len(fields)-1,22)
            s=w.add_worksheet('来源与版本');rows=[['版本',v['id']],['类型',v['kind']],['完整周期',v['start']+'至'+v['end']],['修订',v['revision']],['原文件',v['filename']],['SHA256',v['source_hash']],['说明','原声仅示例；分值直接接收；原始代号不等同于已核定SRM主体。']]
            for i,row in enumerate(rows):s.write_row(i,0,row)
            s.set_column(0,0,18);s.set_column(1,1,80)
        return path
