"""独立内网只读路由，与本机管理API和令牌隔离。"""
from datetime import date
from typing import Literal
import ipaddress
import json
import logging
from pathlib import Path
import shutil
import socket
import threading
import time
from urllib.parse import urlparse

from fastapi import FastAPI,Request
from fastapi.responses import FileResponse,JSONResponse,HTMLResponse,RedirectResponse
from starlette.middleware.gzip import GZipMiddleware

from .lan_publication import SnapshotPublisher,validate_config,atomic_json

LAN_ASSETS = [('lan.html','text/html'), ('lan.js','application/javascript'), ('lan.css','text/css'),
              ('score-ui.js','application/javascript'), ('score.css','text/css'),
              ('abnormal-details.js','application/javascript')]


def _address(value):
    try:
        address=ipaddress.ip_address(value)
        return address.ipv4_mapped if address.version==6 and address.ipv4_mapped else address
    except ValueError:return None


def create_lan_app(publisher,assets,config,*,version):
    config=validate_config(config);assets=Path(assets)
    networks=[ipaddress.ip_network(v) for v in config['allowed_subnets']]
    local_addresses={_address('127.0.0.1'),_address('::1')}
    try:local_addresses.update(_address(a[4][0]) for a in socket.getaddrinfo(socket.gethostname(),None))
    except OSError:pass
    def permitted(address):return address is not None and (address.is_loopback or any(address.version==n.version and address in n for n in networks))
    app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    app.add_middleware(GZipMiddleware,minimum_size=1024)
    @app.middleware('http')
    async def readonly(request:Request,call_next):
        peer=_address(request.client.host if request.client else '')
        host=urlparse('//'+request.headers.get('host','')).hostname
        valid_host=host in {'localhost',socket.gethostname().lower()} or permitted(_address(host or ''))
        if not permitted(peer) or not valid_host:return JSONResponse({'detail':'仅允许指定内网网段访问'},status_code=403)
        if request.method not in {'GET','HEAD'}:return JSONResponse({'detail':'内网页面仅供只读查看，管理请使用本机入口'},status_code=405)
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        return response
    @app.api_route('/api/health',methods=['GET','HEAD'])
    def health():return dict(app='supply-dashboard-lan',version=version,readonly=True)
    @app.api_route('/api/view',methods=['GET','HEAD'])
    def view():
        try:return publisher.view()
        except (OSError,ValueError):return JSONResponse({'detail':'尚无完整发布数据，请稍后刷新'},status_code=503)
    @app.get('/api/robot-report')
    def robot_report(period: Literal['daily', 'weekly'], date: date):
        from .report_distribution import build_report
        from sqlite3 import Error as SQLiteError
        try:
            return build_report(publisher.data_dir, publisher.view(), period, date)
        except (OSError, SQLiteError, ValueError, KeyError, TypeError) as exc:
            logging.warning('供应商报表暂不可读取：%s', type(exc).__name__)
            return JSONResponse({'detail': '看板报表暂不可读取，请稍后重试'}, status_code=503)
    @app.api_route('/api/publication-status',methods=['GET','HEAD'])
    def status():return {**publisher.status(),'version':version}
    @app.get('/manage')
    def manage(request:Request,section:str='feedback'):
        peer=_address(request.client.host if request.client else '')
        if peer is None or not (peer.is_loopback or peer in local_addresses):
            return HTMLResponse('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>考核数据录入</title><p>请在发布看板的电脑上打开本机看板，在“数据与运行”中上传负反馈或录入特殊变动。</p><a href="/">返回看板</a></html>')
        try:
            state=json.loads((publisher.data_dir/'运行状态.json').read_text(encoding='utf-8'))
            port=state['port']
            if isinstance(port,bool) or not isinstance(port,int) or not 1024<=port<=65535:raise ValueError('端口无效')
        except (OSError,ValueError,KeyError):return HTMLResponse('<meta charset="utf-8"><p>本机管理入口暂不可用，请重新启动看板。</p>',status_code=503)
        anchor='special-adjustments' if section=='special' else 'feedback-upload'
        return RedirectResponse(f'http://127.0.0.1:{port}/score-management#{anchor}')
    @app.api_route('/downloads/monthly.xlsx',methods=['GET','HEAD'])
    def download(v:str|None=None):
        try:path=publisher.download(v)
        except (OSError,ValueError):return JSONResponse({'detail':'参考文件版本已更新或尚不可用，请刷新看板'},status_code=404)
        return FileResponse(path,filename='供应商月度考核与罚款参考.xlsx',media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    from .abnormal_details import install_abnormal_details
    install_abnormal_details(app,publisher.data_dir,publisher)
    for filename,media in LAN_ASSETS:
        # 不暴露文件名参数，不能通过查询字符串请求其他本机文件。
        def endpoint_factory(name,kind):
            def endpoint():return FileResponse(assets/name,media_type=kind)
            return endpoint
        app.add_api_route('/' if filename=='lan.html' else '/'+filename,endpoint_factory(filename,media),methods=['GET','HEAD'])
    return app


class IntranetService:
    def __init__(self,data_dir,frontend_dir,config,*,version):
        self.data_dir=Path(data_dir);self.frontend=Path(frontend_dir);self.config=validate_config(config);self.version=version
        self.publisher=SnapshotPublisher(self.data_dir,self.config);self.server=None;self.thread=None;self.listener=None

    def start(self):
        import uvicorn
        assets=Path(self.config['publication_dir'])/'assets';assets.mkdir(parents=True,exist_ok=True)
        for name,_ in LAN_ASSETS:
            content=(self.frontend/name).read_bytes();temporary=assets/(name+'.tmp');temporary.write_bytes(content);temporary.replace(assets/name)
        self.publisher.refresh()
        listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
        try:listener.bind(('0.0.0.0',self.config['port']));listener.listen(128)
        except Exception:listener.close();raise
        self.listener=listener
        app=create_lan_app(self.publisher,assets,self.config,version=self.version)
        self.server=uvicorn.Server(uvicorn.Config(app,host='0.0.0.0',port=self.config['port'],proxy_headers=False,access_log=False,log_config=None))
        self.thread=threading.Thread(target=self.server.run,kwargs={'sockets':[listener]},daemon=True,name='内网只读看板');self.thread.start()
        for _ in range(100):
            if self.server.started:break
            if not self.thread.is_alive():raise RuntimeError('内网服务未启动')
            time.sleep(.05)
        if not self.server.started:raise RuntimeError('内网服务启动超时')
        self.publisher.start()
        atomic_json(self.data_dir/'intranet/运行状态.json',dict(enabled=True,port=self.config['port'],version=self.version,readonly=True))

    def close(self):
        self.publisher.close()
        if self.server:self.server.should_exit=True
        if self.thread:self.thread.join(8)
        if self.listener:self.listener.close()


def start_configured_intranet(data_dir,frontend_dir,version,*,self_test=False):
    path=Path(data_dir)/'intranet/settings.json'
    if self_test or not path.is_file():return None
    service=None
    try:
        config=json.loads(path.read_text(encoding='utf-8'))
        if not config.get('enabled'):return None
        service=IntranetService(data_dir,frontend_dir,config,version=version);service.start();return service
    except Exception as exc:
        if service:service.close()
        logging.warning('内网入口未启动：%s',type(exc).__name__)
        try:atomic_json(Path(data_dir)/'intranet/运行状态.json',dict(enabled=False,error='内网入口启动失败，请检查端口、配置及发布目录；本机计算继续运行。'))
        except OSError:pass
        return None
