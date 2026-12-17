"""仅本机可用的正式看板API，页面使用每次启动随机令牌。"""
from contextlib import asynccontextmanager
from datetime import date as Date
from pathlib import Path
import secrets
from urllib.parse import urlparse
import asyncio
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse
from starlette.background import BackgroundTask
from .storage import ResultStore
from .jobs import JobManager
from .p0 import preview_workbook,commit_preview
from .export import create_export
from .detail_exports import DetailExportManager
from .automation import AutomationManager
from .feedback import FeedbackStore
from .assessment_ledger import AssessmentLedger
from .assessment_data import month_status
from .feedback_binding import BindingStore
from .manual_violations import ManualViolations,supplier_reference
from .periods import PeriodSummaries, day as period_day, shanghai_today
from .monthly_status import shortage_preparation
from .monthly_orders import VERSION as MONTHLY_ORDERS_VERSION
from .monthly_order_batches import business_window
from .assessment_receivables import Receivables
from .monthly_reports import MonthlyReports
from .monthly_workflow import MonthlyWorkflow

VERSION='2026.12.17.1'
METRICS={'shortage','timeliness','procurement','refund'}
LOCAL={'127.0.0.1','localhost'}


def create_app(data_dir:Path,frontend_dir:Path|None=None):
    data_dir=Path(data_dir).resolve(); data_dir.mkdir(parents=True,exist_ok=True)
    store=ResultStore(data_dir/'results.sqlite3'); manager=JobManager(store,data_dir)
    detail_exports=DetailExportManager(store,data_dir/'detail_exports')
    automation=AutomationManager(store,manager,data_dir)
    from .weekly_shipping import WeeklyShippingSync
    weekly_shipping=WeeklyShippingSync(data_dir,lambda: automation.config)
    from .supplier_directory import SupplierDirectorySync
    supplier_directory=SupplierDirectorySync(data_dir,lambda:automation.config)
    feedback=FeedbackStore(store,data_dir/'feedback')
    bindings=BindingStore(store,feedback,data_dir/'feedback_bindings')
    manual=ManualViolations(store,data_dir/'manual_violations')
    ledger=AssessmentLedger(store,manual)
    receivables=Receivables(store,manual)
    monthly_reports=MonthlyReports(store,feedback,bindings,manual,data_dir/'monthly_reports')
    monthly_workflow=MonthlyWorkflow(data_dir,automation,manager,monthly_reports)
    periods=PeriodSummaries(store,data_dir/'periods')
    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        detail_exports.start()
        automation.start()
        supplier_directory.start()
        periods.start()
        monthly_workflow.start()
        app.state.score_monthly.start()
        app.state.score_sync.start()
        weekly_shipping.start()
        yield
        weekly_shipping.close()
        app.state.score_sync.close()
        supplier_directory.close()
        app.state.score_monthly.close()
        monthly_workflow.close()
        periods.close()
        automation.close()
        manager.close()
        detail_exports.close()
    app=FastAPI(title='供给运营指标看板',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
    app.state.token=secrets.token_urlsafe(32); app.state.store=store; app.state.jobs=manager
    app.state.import_lock=asyncio.Lock()
    app.state.detail_exports=detail_exports
    app.state.automation=automation
    app.state.supplier_directory=supplier_directory
    app.state.feedback=feedback
    app.state.bindings=bindings
    app.state.ledger=ledger
    app.state.receivables=receivables
    app.state.monthly_reports=monthly_reports
    app.state.monthly_workflow=monthly_workflow
    app.state.manual=manual
    app.state.periods=periods
    from .score_api import install_score_api
    install_score_api(app,store,feedback,automation,data_dir,frontend_dir)
    from .abnormal_details import install_abnormal_details
    install_abnormal_details(app,data_dir)

    @app.middleware('http')
    async def secure(request,call_next):
        hostname=urlparse('//'+request.headers.get('host','')).hostname
        if hostname not in LOCAL: return JSONResponse({'detail':'仅允许本机访问'},status_code=403)
        path=request.url.path
        if path.startswith('/api/') and path!='/api/health':
            token=request.headers.get('x-dashboard-token')
            if path=='/api/export' and token is None: token=request.query_params.get('token')
            if not token or not secrets.compare_digest(token,app.state.token):
                return JSONResponse({'detail':'访问令牌无效，请从启动页面重新打开'},status_code=401)
        if request.method not in ('GET','HEAD','OPTIONS'):
            origin=request.headers.get('origin')
            if origin:
                parsed=urlparse(origin)
                if parsed.scheme!='http' or parsed.hostname not in LOCAL or parsed.netloc!=request.headers.get('host'):
                    return JSONResponse({'detail':'拒绝非本机页面写入请求'},status_code=403)
            elif request.headers.get('sec-fetch-site') in ('cross-site','same-site'):
                return JSONResponse({'detail':'拒绝跨站写入请求'},status_code=403)
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.exception_handler(ValueError)
    async def invalid(request,exc): return JSONResponse({'detail':str(exc)},status_code=400)
    @app.exception_handler(RequestValidationError)
    async def invalid_request(request,exc): return JSONResponse({'detail':'请求参数格式不正确，请检查日期、月份及必填字段'},status_code=422)

    @app.get('/api/health')
    def health(): return {'app':'supply-dashboard','version':VERSION}
    @app.get('/api/status')
    def status(summary:bool=False):
        results=store.list_result_references() if summary else store.list_results()
        return {'stage':'四项日指标与外部评分已接通；正式月报及考核核定待来源','data_dir':str(data_dir),'jobs':manager.list(),'p0_versions':store.list_p0(),'results':results,'supplier_directory':supplier_directory.status()}
    def period_args(kind,start,month,as_of):
        if as_of and period_day(as_of)>shanghai_today():raise ValueError('观察日期不能晚于今天')
        if kind=='week' and month is not None or kind=='mtd' and start is not None:raise ValueError('周期参数不匹配')
        return dict(start=start,month=month,as_of=as_of)
    @app.get('/api/periods')
    def period_summary(kind:str,start:str|None=None,month:str|None=None,as_of:str|None=None):
        return periods.summary(kind,**period_args(kind,start,month,as_of))
    @app.get('/api/periods/export')
    def period_export(kind:str,start:str|None=None,month:str|None=None,as_of:str|None=None):
        path=periods.export(kind,**period_args(kind,start,month,as_of))
        return FileResponse(path,filename='周期汇总与原日贡献.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.post('/api/periods/refresh')
    async def period_refresh(request:Request):
        if await read_object(request)!={}:raise ValueError('刷新只登记已保存日贡献，不接受计算或更正参数')
        return await asyncio.to_thread(periods.refresh)
    @app.get('/api/assessment-rules')
    def assessment_rules():
        from .assessment_rules import describe_rules
        return describe_rules()
    @app.get('/api/assessment-data')
    def assessment_data(month:str):
        result=month_status(store,feedback,month);result['manual']=manual.summary(month)
        result['shortage_preparation']=shortage_preparation(data_dir,month)
        result['order_calculator']=dict(version=MONTHLY_ORDERS_VERSION,status='待固定观察批次及七日名单',
            refund_payment_window=[d.isoformat() for d in business_window(month,'refund')],can_publish=False)
        result['monthly_reports']=monthly_reports.summary(month)
        if result['monthly_reports']['reports']:
            result['notice']='当前月表读取已核准独立月报告及其保存版本；缺项继续待来源或核定。报告更正不覆盖旧版，全部罚项齐备后统一确认应缴；积分仍待完整归属周成熟和另行核准。'
            for key in METRICS:
                complete=all(r['payload']['metrics'][key]['complete'] for r in result['monthly_reports']['reports'])
                result['metrics'][key]['status']='已核准独立月指标' if complete else '已核准部分月指标，缺项待来源'
        return result
    @app.get('/api/monthly-workflow')
    def month_workflow_status(month:str):return monthly_workflow.status(month)
    @app.post('/api/monthly-workflow/run')
    async def month_workflow_run(request:Request):
        body=await read_object(request)
        if set(body)!={'month'} or not isinstance(body['month'],str):raise ValueError('仅接收已授权月份，不接收观察日期、名单或指标')
        return monthly_workflow.trigger(body['month'])
    @app.get('/api/monthly-workflow/comparison/export')
    def month_workflow_export(month:str):
        from uuid import uuid4
        folder=data_dir/'monthly_exports';folder.mkdir(exist_ok=True)
        path=monthly_workflow.export(month,folder/(uuid4().hex+'.xlsx'))
        return FileResponse(path,filename='七日十日差异_'+month+'.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.get('/api/monthly-reports')
    def monthly_report_list(month:str):
        from decimal import Decimal
        data=monthly_reports.summary(month);confirmed=[receivables.summary(r['id']) for r in receivables.list(month)]
        data['financial_totals']=dict(count=len(confirmed),**{key:str(sum((Decimal(r[key]) for r in confirmed),Decimal(0))) for key in ('paid','unpaid','overpaid')}) if confirmed else None
        return data
    @app.get('/api/monthly-reports/export')
    def monthly_report_export(month:str,candidate_id:str|None=None,query:str=''):
        from uuid import uuid4
        folder=data_dir/'monthly_exports';folder.mkdir(exist_ok=True)
        path=monthly_reports.export(month,folder/(uuid4().hex+'.xlsx'),candidate_id=candidate_id,query=query)
        return FileResponse(path,filename='月度指标与罚款_'+month+'.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.get('/api/monthly-reports/candidates/{identity}')
    def monthly_candidate(identity:str):
        candidate=monthly_reports.get(identity)
        summary=monthly_reports.summary(candidate['month'])
        candidate['approval_available']=next(r['approval_available'] for r in summary['candidates'] if r['id']==identity)
        return candidate
    @app.post('/api/monthly-reports/approve')
    async def monthly_approve(request:Request):
        body=await read_object(request)
        if set(body)!={'candidate_id','reviewer','evidence','acknowledged'} or body['acknowledged'] is not True:raise ValueError('只允许核准已生成候选编号，不接收自填指标或罚款')
        return await asyncio.to_thread(monthly_reports.approve,body['candidate_id'],body['reviewer'],body['evidence'])
    @app.get('/api/manual-violations')
    def manual_list():return manual.events()
    @app.get('/api/manual-violations/summary')
    def manual_summary(month:str):return manual.summary(month)
    @app.post('/api/manual-violations/preview')
    async def manual_preview(request:Request):
        body=await read_object(request)
        supplier=await asyncio.to_thread(supplier_reference,body.get('supplier_no'),automation.config,data_dir/'manual_violations'/'connection')
        return await asyncio.to_thread(manual.preview,body,supplier)
    @app.post('/api/manual-violations/void-preview')
    async def manual_void_preview(request:Request):
        body=await read_object(request)
        if set(body)!={'id','reason','reviewer','evidence'}:raise ValueError('撤销须提供版本、理由、核定人和依据')
        return await asyncio.to_thread(manual.preview_void,body['id'],body['reason'],body['reviewer'],body['evidence'])
    @app.post('/api/manual-violations/commit')
    async def manual_commit(request:Request):
        body=await read_object(request)
        if set(body)!={'preview_id'}:raise ValueError('确认仅接收预览编号')
        async with app.state.import_lock:return await asyncio.to_thread(manual.commit,body['preview_id'])
    @app.post('/api/manual-violations/review')
    async def manual_review(request:Request):
        body=await read_object(request)
        if set(body)-{'month','reviewer','evidence','acknowledged','redline_clear'} or not {'month','reviewer','evidence','acknowledged'}<=set(body) or body['acknowledged'] is not True or not isinstance(body.get('redline_clear',False),bool):raise ValueError('须明确确认本月人工违规资料，红线无违规须单独明确确认')
        async with app.state.import_lock:return await asyncio.to_thread(manual.review,body['month'],body['reviewer'],body['evidence'],redline_clear=body.get('redline_clear',False))
    @app.get('/api/manual-violations/export')
    def manual_export(month:str):
        path=manual.export(month)
        return FileResponse(path,filename='人工违规核定及历史_'+month+'.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.get('/api/assessment-ledger')
    def assessment_ledger(supplier_no:str|None=None):
        return ledger.summary(supplier_no) if supplier_no else {'entries':ledger.entries(),'status':'只读台账；正式核准后才入账'}
    @app.get('/api/assessment-receivables')
    def financial_list(month:str,supplier_no:str|None=None):
        records=[receivables.summary(r['id']) for r in receivables.list(month,supplier_no)]
        with store.connect() as c:
            reports=c.execute("SELECT id,payload FROM assessment_reports WHERE month=? AND status='approved' ORDER BY created_at DESC",(month,)).fetchall()
        import json
        previews=[];pending=[]
        applied={identity for record in records for identity in [record['receivable']['report_id'],*[v['report_id'] for v in record['adjustments']]]}
        for row in reports:
            p=json.loads(row['payload'])
            if supplier_no and p.get('supplier_no')!=supplier_no:continue
            if row['id'] in applied:continue
            original=next((r for r in records if r['receivable']['supplier_no']==p.get('supplier_no')),None)
            try:previews.append(dict(**(receivables.preview_adjustment(original['receivable']['id'],row['id']) if original else receivables.preview(row['id'])),kind='adjustment' if original else 'initial'))
            except ValueError as e:pending.append(dict(report_id=row['id'],status=str(e)))
        return dict(records=records,previews=previews,pending=pending,
            notice='全部罚项齐备后统一确认应缴；报告更正追加核准差额、保留原账，多缴待人工处理，不自动退款；缴纳与核销不改变积分余额。')
    @app.post('/api/assessment-receivables/confirm')
    async def financial_confirm(request:Request):
        body=await read_object(request)
        if set(body)!={'report_id','reviewer','evidence','acknowledged'} or body['acknowledged'] is not True:raise ValueError('应缴确认只接收核准报告编号、确认人、依据及明确确认，不接收自填金额')
        return await asyncio.to_thread(receivables.confirm,body['report_id'],body['reviewer'],body['evidence'])
    @app.post('/api/assessment-receivables/adjust')
    async def financial_adjust(request:Request):
        body=await read_object(request)
        if set(body)!={'receivable_id','report_id','previous_report_id','reviewer','evidence','reason','acknowledged'} or body['acknowledged'] is not True:raise ValueError('更正仅接收已核准报告及前版本、确认人、依据和理由，不接收手填差额')
        body.pop('acknowledged')
        return await asyncio.to_thread(receivables.adjust,**body)
    @app.get('/api/assessment-receivables/export')
    def financial_export(month:str,supplier_no:str|None=None):
        from uuid import uuid4
        folder=data_dir/'financial_exports';folder.mkdir(exist_ok=True)
        path=receivables.export(month,folder/(uuid4().hex+'.xlsx'),supplier_no=supplier_no)
        return FileResponse(path,filename='应缴缴纳核销_'+month+'.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.post('/api/assessment-payments')
    async def financial_receive(request:Request):
        body=await read_object(request)
        if set(body)!={'receivable_id','receipt_no','paid_date','amount','registered_by','evidence'}:raise ValueError('缴纳记录必填字段不完整或含未知字段')
        return await asyncio.to_thread(receivables.receive,**body)
    @app.post('/api/assessment-reconciliations')
    async def financial_reconcile(request:Request):
        body=await read_object(request)
        if set(body)!={'payment_id','reconciled_date','reviewer','evidence'}:raise ValueError('核销须引用已登记付款并提供日期、核销人和依据')
        return await asyncio.to_thread(receivables.reconcile,**body)
    @app.get('/api/feedback')
    def feedback_list():return feedback.versions()
    @app.post('/api/feedback/preview')
    async def feedback_preview(request:Request,start:str,end:str,kind:str,filename:str):
        content=bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content)>32*1024**2:raise ValueError('评分文件超过32MB限制')
        return await asyncio.to_thread(feedback.preview,bytes(content),start,end,kind,filename)
    @app.post('/api/feedback/commit')
    async def feedback_commit(request:Request):
        body=await read_object(request)
        if set(body)!={'preview_id'} or not isinstance(body['preview_id'],str):raise ValueError('确认评分只接收预览编号')
        async with app.state.import_lock:
            return await asyncio.to_thread(feedback.commit,body['preview_id'])
    @app.get('/api/feedback/{identity}')
    def feedback_get(identity:str):return feedback.get(identity)
    @app.get('/api/feedback/{identity}/binding')
    def binding_get(identity:str):
        feedback.get(identity,False)
        return bindings.latest(identity)
    @app.post('/api/feedback/{identity}/binding')
    async def binding_save(identity:str,request:Request):
        if await read_object(request)!={}:raise ValueError('名单由服务器从SRM获取，不接受网页指定分数或名单')
        async with app.state.import_lock:
            return await asyncio.to_thread(bindings.acquire,identity,automation.config)
    @app.get('/api/feedback-bindings/{identity}/export')
    def binding_export(identity:str):
        path=bindings.export(identity)
        return FileResponse(path,filename='周期考核名单与奖罚候选.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.get('/api/feedback/{identity}/export')
    def feedback_export(identity:str):
        path=feedback.export(identity)
        return FileResponse(path,filename='外部评分_'+identity[:8]+'.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.get('/api/automation')
    def auto_status():return automation.status()
    @app.post('/api/automation/config')
    async def auto_config(request:Request):return await asyncio.to_thread(automation.configure,await read_object(request))
    @app.post('/api/automation/run')
    def auto_run():
        if not automation.config['enabled']:raise ValueError('请先保存配置并启用自动更新')
        return automation.trigger()
    @app.post('/api/automation/retry')
    async def auto_retry(request:Request):
        body=await read_object(request)
        if set(body)!={'dashboard_date','metric'} or any(not isinstance(v,str) for v in body.values()):raise ValueError('重试参数无效')
        if not automation.config['enabled']:raise ValueError('请先启用自动更新')
        automation.retry(body['dashboard_date'],body['metric'])
        return automation.trigger()
    @app.get('/api/results')
    def results(date:str,version:str|None=None,metric:str='shortage'):
        Date.fromisoformat(date)
        if metric not in METRICS:raise ValueError('指标类型无效')
        return store.get_result(metric,date,version)
    @app.get('/api/metric-results')
    def metric_results(date:str):
        Date.fromisoformat(date)
        saved=store.list_results();output={}
        for metric in sorted(METRICS):
            dates=[r['business_date'] for r in saved if r['metric']==metric and r['business_date']<=date]
            output[metric]=store.get_result(metric,max(dates)) if dates else None
        return output
    @app.get('/api/dashboard-days')
    def daily_days(date:str,days:int=14):
        from .dashboard_days import dashboard_days
        return dashboard_days(store,date,days)
    @app.get('/api/presentation-days')
    def view_days(start:str,end:str):
        from .presentation import presentation_days
        return presentation_days(store,start,end)
    @app.post('/api/detail-exports')
    async def submit_detail_export(request:Request):
        return await asyncio.to_thread(detail_exports.submit,await read_object(request))
    @app.get('/api/detail-exports')
    def list_detail_exports():
        return detail_exports.list()
    @app.get('/api/detail-exports/{identity}')
    def get_detail_export(identity:str):
        result=detail_exports.get(identity)
        if result is None:raise HTTPException(404,'导出任务不存在')
        return result
    @app.get('/api/detail-exports/{identity}/download')
    def download_detail_export(identity:str):
        result=detail_exports.get(identity)
        if result is None:raise HTTPException(404,'导出任务不存在')
        if result['status']!='succeeded':raise HTTPException(409,'明细尚未生成成功')
        path=Path(result['file'])
        if not path.is_file():raise HTTPException(404,'明细文件已不存在，请重新导出')
        return FileResponse(path,filename='看板核查明细_'+identity[:8]+'.xlsx')
    @app.get('/api/presentation-export')
    def view_export(start:str,end:str,view:str='daily',channel:str='all',p0:str='all',section:str='core',query:str='',owner:str=''):
        from .presentation import presentation_export
        path=presentation_export(store,start,end,data_dir/'exports',view,channel,p0,section,query,owner)
        return FileResponse(path,filename='看板当前筛选.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.post('/api/presentation-export')
    async def view_export_post(request:Request):
        from .presentation import presentation_export
        body=await read_object(request)
        allowed={'start','end','view','channel','p0','section','query','owner','visible_keys'}
        if set(body)-allowed or not {'start','end'}<=set(body):raise ValueError('导出参数无效')
        if any(not isinstance(v,str) for k,v in body.items() if k!='visible_keys'):raise ValueError('导出筛选须为文本')
        path=await asyncio.to_thread(presentation_export,store,folder=data_dir/'exports',**body)
        return FileResponse(path,filename='看板当前筛选.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.get('/api/dashboard-export')
    def daily_export(date:str,days:int=14,p0:str='all',daily_section:str='core'):
        from .dashboard_days import export_dashboard
        path=export_dashboard(store,date,days,data_dir/'exports',p0,daily_section)
        return FileResponse(path,filename='日数据趋势_'+date+'.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))
    @app.get('/api/p0')
    def p0_list(): return store.list_p0()
    @app.post('/api/p0/preview')
    async def preview(request:Request,month:str,filename:str):
        content=bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content)>32*1024*1024: raise ValueError('P0文件超过32MB限制')
        return await asyncio.to_thread(preview_workbook,bytes(content),month,filename,data_dir/'p0_uploads')
    @app.post('/api/p0/commit')
    async def commit(request:Request):
        body=await read_object(request)
        async with app.state.import_lock:
            return await asyncio.to_thread(commit_preview,store,data_dir/'p0_uploads',body.get('preview_id'))
    @app.post('/api/jobs')
    async def submit(request:Request):
        inputs=await read_object(request)
        metric=inputs.get('metric','shortage')
        if metric not in METRICS:raise ValueError('指标类型无效')
        if metric!='shortage':
            from .order_inputs import validate_order_inputs
            inputs=validate_order_inputs(inputs)
            return submit_validated(inputs,metric)
        for field in ('business_date','plan_path','master_path','supply_path','rules_path','snapshot_date','mapping_date'):
            if not inputs.get(field): raise ValueError(f'缺少输入字段：{field}')
            if not isinstance(inputs[field],str): raise ValueError(f'{field}必须为文本')
        business=Date.fromisoformat(inputs['business_date']); snapshot=Date.fromisoformat(inputs['snapshot_date'])
        if (snapshot-business).days!=1: raise ValueError('快照日期必须为业务日期T+1')
        inputs.setdefault('supply_date',business.isoformat())
        Date.fromisoformat(inputs['mapping_date'])
        for field in ('plan_path','master_path','supply_path','rules_path','mapping_path','srm_history_path'):
            value=inputs.get(field)
            if value is not None and not isinstance(value,str): raise ValueError(f'{field}必须为本机文件路径文本')
            if value and (not Path(value).is_absolute() or not Path(value).is_file()): raise ValueError(f'{field}不是可读取的本机绝对文件路径')
        if inputs.get('p0_version') is not None and not isinstance(inputs['p0_version'],str): raise ValueError('P0版本必须为文本')
        correction=inputs.get('correction',False)
        if not isinstance(correction,bool): raise ValueError('correction必须为布尔值')
        from .inputs import validate_inputs
        inputs=validate_inputs(inputs)
        return submit_validated(inputs,metric)

    def submit_validated(inputs,metric):
        correction=inputs.get('correction',False)
        if not isinstance(correction,bool):raise ValueError('correction必须为布尔值')
        original=store.get_result(metric,inputs['business_date'])
        if original and not correction: raise ValueError('该日期已有原结果，请选择另存更正版本')
        if correction and not original: raise ValueError('没有原结果，不能创建更正版本')
        version=inputs.get('p0_version')
        if version:
            p0=store.get_p0(version)
            if not p0 or p0['month']!=inputs['business_date'][:7]: raise ValueError('P0版本不存在或不属于业务月份')
        else:
            available=[p for p in store.list_p0() if p['month']==inputs['business_date'][:7]]
            inputs['p0_version']=available[0]['id'] if available else None
        return manager.submit(inputs)
    @app.get('/api/jobs')
    def jobs(): return manager.list()
    @app.get('/api/jobs/{identity}')
    def job(identity:str):
        result=manager.get(identity)
        if not result: raise HTTPException(404,'任务不存在')
        return result
    @app.get('/api/export')
    def export(date:str,version:str|None=None,supplier:str|None=None,owner:str|None=None,p0:str='all',scope:str='all',daily_section:str='core',supplier_query:str='',metric:str='shortage'):
        result=results(date,version,metric)
        if result is None: raise HTTPException(404,'所选日期/版本尚无真实结果')
        if metric=='refund':p0='exclude'
        path=create_export(result,data_dir/'exports',supplier,owner,p0,scope=scope,daily_section=daily_section,supplier_query=supplier_query)
        return FileResponse(path,filename=f'{metric}_核查_{date}.xlsx',background=BackgroundTask(path.unlink,missing_ok=True))

    @app.get('/{resource:path}')
    def static(resource:str):
        if frontend_dir is None:
            if resource in ('','index.html'): return HTMLResponse('<h1>供给运营指标看板</h1><p>前端资源尚未配置；真实数据API已启动。</p>')
            raise HTTPException(404,'页面不存在')
        root=Path(frontend_dir).resolve(); file=(root/(resource or 'index.html')).resolve()
        if not file.is_relative_to(root) or not file.is_file(): raise HTTPException(404,'页面资源不存在')
        if file.name=='index.html':
            return HTMLResponse(file.read_text(encoding='utf-8').replace('__API_TOKEN__',app.state.token))
        return FileResponse(file)
    return app


async def read_object(request):
    try: body=await request.json()
    except Exception as e: raise ValueError('请求正文不是有效JSON') from e
    if not isinstance(body,dict): raise ValueError('请求正文必须为JSON对象')
    return body
