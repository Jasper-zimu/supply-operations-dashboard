import json
import os
from pathlib import Path
import subprocess


def run_guard(project,data):
    root=Path(__file__).resolve().parents[1]
    powershell=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    return subprocess.run([str(powershell),'-NoProfile','-ExecutionPolicy','Bypass','-File',str(root/'tools/守护看板.ps1'),'-ProjectRoot',str(project),'-DataDir',str(data),'-Once'],capture_output=True,timeout=20)


def test_watchdog_waits_for_missing_data_drive_and_never_creates_empty_database(tmp_path):
    project=tmp_path/'project';project.mkdir();data=tmp_path/'missing-data'
    result=run_guard(project,data);assert result.returncode==0,result.stderr
    assert not data.exists()
    state=json.loads((project/'运维/守护状态.json').read_text(encoding='utf-8'))
    assert state['state']=='等待数据盘'


def test_reused_pid_of_an_unrelated_process_does_not_suppress_recovery(tmp_path):
    project=tmp_path/'project';project.mkdir();data=tmp_path/'data';data.mkdir()
    (data/'运行状态.json').write_text(json.dumps({'pid':os.getpid(),'port':9}),encoding='utf-8')
    result=run_guard(project,data);assert result.returncode==0,result.stderr
    state=json.loads((project/'运维/守护状态.json').read_text(encoding='utf-8'))
    assert state['state']=='等待项目程序'


def test_app_name_on_reused_port_cannot_override_unrelated_process_identity(tmp_path):
    import http.server,threading
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200);self.send_header('Content-Type','application/json');self.end_headers();self.wfile.write(b'{"app":"supply-dashboard"}')
        def log_message(self,*args):pass
    server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        project=tmp_path/'project';project.mkdir();data=tmp_path/'data';data.mkdir()
        (data/'运行状态.json').write_text(json.dumps({'pid':os.getpid(),'port':server.server_port}),encoding='utf-8')
        result=run_guard(project,data);assert result.returncode==0,result.stderr
        state=json.loads((project/'运维/守护状态.json').read_text(encoding='utf-8'))
        assert state['state']=='等待项目程序'
    finally:server.shutdown();server.server_close();thread.join()
