"""本机考核录入接口；沿主程序令牌/同源保护，不提供内网写入口。"""
import asyncio
from datetime import date,timedelta
import json
import sqlite3
from pathlib import Path
from fastapi import Request,HTTPException
from fastapi.responses import HTMLResponse

from .score_adjustments import ScoreAdjustments
from .score_monthly import ScoreMonthlyManager,public_results
from .supplier_score import catalogue,LocalScoreSync,build_score_snapshot
from .supplier_directory import load_directory
from .manual_violations import supplier_reference
from .feedback import parse_workbook
from .scoring_policy import week_start
from .shortage_revocations import read_shortage_revocations


def validate_weekly_feedback_suppliers(data,store):
    directory=load_directory(store.path.parent)
    with store.connect() as connection:
        _,historical_aliases=catalogue(connection,asof=data['end'])
        _,current_aliases=catalogue(connection)
    matched=set()
    archived=0
    for row in data['scores']:
        code=row['code']
        ids=historical_aliases.get(code) or current_aliases.get(code) or set()
        if len(ids)==1:
            number=next(iter(ids))
            if number in matched:
                raise ValueError('同一供应商主体存在多个评分，不能重复入账')
            matched.add(number)
            continue
        if not ids and directory is not None:
            candidates=set(directory.names.get(code,()))
            if code in directory.by_no:candidates.add(code)
            if candidates and all(not directory.active(directory.by_no[n]) for n in candidates):
                archived+=1
                continue
        raise ValueError('供应商代号未唯一匹配合作主体，请核对：'+code)
    return archived


def install_score_api(app,store,feedback,automation,data_dir,frontend_dir):
    adjustments=ScoreAdjustments(store);monthly=ScoreMonthlyManager(data_dir)
    app.state.score_adjustments=adjustments;app.state.score_monthly=monthly
    app.state.score_sync=LocalScoreSync(store)
    app.state.score_supplier_resolver=lambda no:supplier_reference(no,automation.config,Path(data_dir)/'supplier_score/supplier_validation')

    def sync():
        return app.state.score_sync.once()

    async def body(request):
        try:value=await request.json()
        except Exception as e:raise ValueError('请求正文不是有效JSON') from e
        if not isinstance(value,dict):raise ValueError('请求正文须为对象')
        return value

    def validate_week(start,end):
        a,b=date.fromisoformat(start),date.fromisoformat(end)
        if a!=week_start(a) or b!=a+timedelta(days=6):
            raise ValueError('请选择完整自然周，从周一到周日')

    @app.get('/score-management')
    def page():
        if frontend_dir is None:raise HTTPException(404,'管理页面资源未配置')
        path=Path(frontend_dir)/'score-management.html'
        if not path.is_file():raise HTTPException(503,'管理页面正在部署')
        return HTMLResponse(path.read_text(encoding='utf-8').replace('__API_TOKEN__',app.state.token))

    @app.get('/api/score/suppliers')
    def suppliers():
        from .supplier_directory import load_directory
        directory=load_directory(data_dir)
        if directory is not None:return directory.members()
        with store.connect() as c:roster,_=catalogue(c)
        return [dict(supplier_no=no,supplier_name=r['supplier'],owner=r['owner']) for no,r in sorted(roster.items(),key=lambda v:v[1]['supplier'])]

    @app.get('/api/score/summary')
    async def summary():return await asyncio.to_thread(build_score_snapshot,store.path)

    @app.get('/api/score/adjustments')
    def events():return adjustments.events()

    @app.get('/api/score/shortage-revocations')
    def shortage_revocations():return read_shortage_revocations(data_dir)

    @app.post('/api/score/adjustments')
    async def record(request:Request):
        values=await body(request)
        # 不接受客户端供应商名称、日期或负责人作为正式快照。
        if set(values)!={'supplier_no','kind','sign','amount','reason','request_id'}:raise ValueError('特殊变动参数不完整或含不支持字段')
        async with app.state.import_lock:
            supplier=await asyncio.to_thread(app.state.score_supplier_resolver,values['supplier_no'])
            if supplier.get('cooperation_status')!=2 or supplier.get('deleted')!=0:raise ValueError('所选供应商当前不是有效合作主体')
            supplier={**supplier,'owner':str(supplier.get('owner') or supplier.get('responsible_person') or '')}
            result=await asyncio.to_thread(adjustments.record,values,supplier)
            try:await asyncio.to_thread(sync)
            except (OSError,ValueError,sqlite3.Error):return {**result,'sync_status':'待同步','sync_message':'已保存，本地事实更新暂未完成，后台将自动重试。'}
            return {**result,'sync_status':app.state.score_sync.status}

    @app.post('/api/score/adjustments/void')
    async def void(request:Request):
        values=await body(request)
        if set(values)!={'id','reason','request_id'}:raise ValueError('撤销须提供原记录、理由和请求编号')
        async with app.state.import_lock:
            result=await asyncio.to_thread(adjustments.void,values['id'],values['reason'],values['request_id'])
            try:await asyncio.to_thread(sync)
            except (OSError,ValueError,sqlite3.Error):return {**result,'sync_status':'待同步','sync_message':'已保存，本地事实更新暂未完成，后台将自动重试。'}
            return {**result,'sync_status':app.state.score_sync.status}

    @app.post('/api/score/feedback/preview')
    async def feedback_preview(request:Request,start:str,end:str,filename:str):
        validate_week(start,end);content=bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content)>32*1024**2:raise ValueError('评分文件不能超过32MB')
        data=await asyncio.to_thread(parse_workbook,bytes(content),start,end,'period',filename)
        archived=await asyncio.to_thread(validate_weekly_feedback_suppliers,data,store)
        result=await asyncio.to_thread(feedback.preview,bytes(content),start,end,'period',filename)
        return {**result,'archived_score_count':archived,
                'warnings':[f'{archived} 家原始记录对应已停用供应商，仅保留源评分和原声。'] if archived else []}

    @app.post('/api/score/feedback/commit')
    async def feedback_commit(request:Request):
        values=await body(request)
        if set(values)!={'preview_id'}:raise ValueError('保存评分只接收已校验预览编号')
        identity=values['preview_id']
        if not isinstance(identity,str) or len(identity)!=32 or any(c not in '0123456789abcdef' for c in identity):raise ValueError('评分预览编号无效')
        async with app.state.import_lock:
            meta_path=feedback.directory/(identity+'.json')
            if not meta_path.is_file():raise ValueError('评分预览不存在')
            meta=json.loads(meta_path.read_text(encoding='utf-8'));validate_week(meta['start'],meta['end'])
            data=await asyncio.to_thread(parse_workbook,(feedback.directory/(identity+'.xlsx')).read_bytes(),meta['start'],meta['end'],'period',meta['filename'])
            await asyncio.to_thread(validate_weekly_feedback_suppliers,data,store)
            result=await asyncio.to_thread(feedback.commit,identity)
            try:await asyncio.to_thread(sync)
            except (OSError,ValueError,sqlite3.Error):return {**result,'sync_status':'待同步','sync_message':'已保存，本地事实更新暂未完成，后台将自动重试。'}
            return {**result,'sync_status':app.state.score_sync.status}

    @app.get('/api/score/monthly')
    def monthly_list():
        from .supplier_directory import load_directory,project_score
        return project_score({'monthly_reports':public_results(data_dir)},load_directory(data_dir))['monthly_reports']

    @app.post('/api/score/monthly/run')
    async def monthly_run(request:Request):
        values=await body(request)
        if set(values)!={'month'}:raise ValueError('月重算只接收考核月份')
        return await asyncio.to_thread(monthly.run,values['month'])

    return monthly
