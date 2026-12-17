import json


def test_selftest_never_opens_configured_production_intranet(tmp_path,monkeypatch):
    from app.lan_server import start_configured_intranet
    settings=tmp_path/'intranet/settings.json';settings.parent.mkdir();settings.write_text('{invalid',encoding='utf-8')
    assert start_configured_intranet(tmp_path,tmp_path,'test',self_test=True) is None


def test_broken_intranet_config_does_not_stop_local_application(tmp_path):
    from app.lan_server import start_configured_intranet
    settings=tmp_path/'intranet/settings.json';settings.parent.mkdir();settings.write_text('{invalid',encoding='utf-8')
    assert start_configured_intranet(tmp_path,tmp_path,'test') is None
    state=json.loads((tmp_path/'intranet/运行状态.json').read_text(encoding='utf-8'))
    assert state['enabled'] is False and '本机计算继续' in state['error']


def test_real_launcher_serves_local_admin_and_separate_lan_then_releases_both(tmp_path):
    import os,re,socket,subprocess,sys,time,urllib.request
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1',0));port=reservation.getsockname()[1]
    settings=tmp_path/'intranet/settings.json';settings.parent.mkdir()
    settings.write_text(json.dumps(dict(enabled=True,port=port,refresh_seconds=60,allowed_subnets=['192.168.40.0/22'],publication_dir=str(tmp_path/'published'))),encoding='utf-8')
    process=subprocess.Popen([sys.executable,str(root/'run_dashboard.py'),'--no-browser','--data-dir',str(tmp_path)],cwd=root,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    local=None;token=None
    try:
        for _ in range(150):
            try:
                runtime=json.loads((tmp_path/'运行状态.json').read_text(encoding='utf-8'));local=runtime['url']
                html=urllib.request.urlopen(local,timeout=1).read().decode();token=re.search(r'name="dashboard-token" content="([^"]+)"',html)[1]
                break
            except (OSError,ValueError):time.sleep(.1)
        assert token
        lan='http://127.0.0.1:'+str(port)
        assert json.load(urllib.request.urlopen(lan+'/api/health'))['readonly']
        view=json.load(urllib.request.urlopen(lan+'/api/view'));assert view['result_count']==0
        assert '__API_TOKEN__' not in urllib.request.urlopen(lan).read().decode()
        from urllib.error import HTTPError
        import pytest
        with pytest.raises(HTTPError) as error:urllib.request.urlopen(urllib.request.Request(lan+'/api/shutdown',method='POST'))
        assert error.value.code==405
    finally:
        if local and token:
            urllib.request.urlopen(urllib.request.Request(local+'/api/shutdown',method='POST',headers={'X-Dashboard-Token':token}),timeout=5).close()
        try:process.wait(timeout=20)
        except subprocess.TimeoutExpired:process.kill();process.wait()
    with socket.socket() as probe:
        assert probe.connect_ex(('127.0.0.1',port))!=0
