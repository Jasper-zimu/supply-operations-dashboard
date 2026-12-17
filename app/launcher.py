"""Windows本机启动、重复启动检测及打包程序自检。"""
import argparse
import json
import logging
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser


def default_data_dir():
    override = os.environ.get('SUPPLY_DASHBOARD_DATA_DIR')
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / 'Documents' / '供给运营指标看板数据'


def request_json(url, *, token=None, method='GET'):
    headers = {'X-Dashboard-Token': token} if token else {}
    req = urllib.request.Request(url, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=3) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser(description='供给运营指标看板本地启动器')
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--report-file', type=Path)
    args = parser.parse_args()
    temporary = tempfile.TemporaryDirectory(prefix='supply-dashboard-selftest-') if args.self_test and not args.data_dir else None
    data_dir = (args.data_dir or (Path(temporary.name) if temporary else default_data_dir())).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / '启动日志.log'
    logging.basicConfig(level=logging.INFO, handlers=[logging.FileHandler(log_path, encoding='utf-8')], force=True)
    lock = None
    lan_service = None
    try:
        if os.name == 'nt':
            import msvcrt
            lock = open(data_dir / '.instance.lock', 'a+b')
            try:
                # Windows拒绝读取另一实例已锁住的字节；用文件大小判断初始化。
                if os.fstat(lock.fileno()).st_size == 0:
                    lock.write(b'0'); lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                for _ in range(25):
                    try:
                        runtime = json.loads((data_dir / '运行状态.json').read_text(encoding='utf-8'))
                        url = f"http://127.0.0.1:{int(runtime['port'])}"
                        if request_json(url + '/api/health').get('app') == 'supply-dashboard':
                            if not args.no_browser:
                                webbrowser.open(url)
                            return
                    except (OSError, ValueError, KeyError):
                        time.sleep(.2)
                raise RuntimeError('看板已在启动中，请稍后重试。')
        from app.server import create_app
        import uvicorn
        root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
        from app.runtime_assets import prepare_frontend
        frontend = prepare_frontend(root / 'frontend', data_dir)
        app = create_app(data_dir, frontend)
        from app.lan_server import start_configured_intranet
        from app.server import VERSION
        lan_service = start_configured_intranet(data_dir, frontend, VERSION, self_test=args.self_test)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(('127.0.0.1', args.port))
        listener.listen(128)
        port = listener.getsockname()[1]
        url = f'http://127.0.0.1:{port}'
        config = uvicorn.Config(app, host='127.0.0.1', port=port, log_config=None, access_log=False)
        server = uvicorn.Server(config)

        @app.post('/api/shutdown')
        async def shutdown():
            server.should_exit = True
            return {'status': '正在关闭'}

        (data_dir / '运行状态.json').write_text(json.dumps({'pid': os.getpid(), 'port': port, 'url': url,
            'frontend_dir': str(frontend), 'bundle_dir': str(root)}, ensure_ascii=False), encoding='utf-8')
        if args.self_test:
            thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
            thread.start()
            try:
                for _ in range(150):
                    if server.started:
                        break
                    if not thread.is_alive():
                        raise RuntimeError('自检服务未能启动，请查看启动日志。')
                    time.sleep(.1)
                health = request_json(url + '/api/health')
                status = request_json(url + '/api/status', token=app.state.token)
                with urllib.request.urlopen(url, timeout=3) as response:
                    html = response.read().decode('utf-8')
                import oss2
                import psycopg2
                report = {'passed': health.get('app') == 'supply-dashboard' and '__API_TOKEN__' not in html and bool(html),
                          'health': health, 'status_keys': list(status), 'frontend_bytes': len(html.encode('utf-8')),
                          'frozen': bool(getattr(sys, 'frozen', False)), 'data_dir': str(data_dir),
                          'connector_modules': {'oss2':oss2.__version__,'psycopg2':psycopg2.__version__}}
                if args.report_file:
                    args.report_file.parent.mkdir(parents=True, exist_ok=True)
                    args.report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                if sys.stdout is not None:
                    print(json.dumps(report, ensure_ascii=False))
                if not report['passed']:
                    raise RuntimeError('程序自检未通过。')
            finally:
                server.should_exit = True
                thread.join(15)
                listener.close()
        else:
            if not args.no_browser:
                def open_after_start():
                    for _ in range(150):
                        if server.started:
                            webbrowser.open(url)
                            return
                        time.sleep(.1)
                threading.Thread(target=open_after_start, daemon=True).start()
            server.run(sockets=[listener])
    except Exception:
        logging.exception('看板启动失败')
        if args.self_test:
            raise
        if os.name == 'nt' and not args.no_browser:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f'看板启动失败，请查看：{log_path}', '供给运营看板', 0x10)
        raise
    finally:
        if lan_service is not None:
            lan_service.close()
        if lock is not None:
            lock.close()
        logging.shutdown()
        if temporary is not None:
            temporary.cleanup()
