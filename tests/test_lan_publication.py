import json
from pathlib import Path
from tests.test_lan_export import assessment
import pytest


def config(tmp_path):
    return dict(enabled=True,port=8765,allowed_subnets=['192.168.40.0/22'],
                publication_dir=str(tmp_path/'published'),refresh_seconds=60)


def reference_book(path):
    from tests.test_shortage import book
    book(path,{'参考':[ ['金额'],[1] ]})
    return path.read_bytes()


def test_atomic_publication_keeps_last_good_view_and_download_on_failure(tmp_path):
    from app.lan_publication import SnapshotPublisher
    book=tmp_path/'reference.xlsx';original=reference_book(book)
    setting=config(tmp_path);setting['monthly_reference']={'workbook_path':str(book)}
    publisher=SnapshotPublisher(tmp_path,setting,builder=lambda:dict(schema='supply-lan-v1',generated_at='first',value=0,assessment=assessment()),automation_reader=lambda:{'enabled':True})
    assert publisher.refresh()
    version=publisher.current_version();view=publisher.view()
    assert view['value']==0 and view['publication_version']==version
    published=publisher.download(version).read_bytes();assert published!=original
    publisher.builder=lambda:dict(schema='supply-lan-v1',generated_at='later',value=0,assessment=assessment())
    assert publisher.refresh() and publisher.current_version()==version
    def failed():raise ValueError('secret-token=xxx C:/private/password.json')
    publisher.builder=failed
    assert not publisher.refresh()
    assert publisher.current_version()==version and publisher.view()==view
    assert publisher.status()['error'] and 'secret-token' not in json.dumps(publisher.status())
    for invalid in ['../password','a'*63,'b'*64]:
        with pytest.raises((ValueError,FileNotFoundError)):publisher.download(invalid)


def test_failed_pointer_replace_does_not_publish_incomplete_generation(tmp_path,monkeypatch):
    from app.lan_publication import SnapshotPublisher
    publisher=SnapshotPublisher(tmp_path,config(tmp_path),builder=lambda:dict(value=1),automation_reader=lambda:{})
    assert publisher.refresh();old=publisher.current_version()
    publisher.builder=lambda:dict(value=2)
    replace=Path.replace
    def fail_pointer(self,target):
        if Path(target).name=='current.json':raise OSError('模拟原子指针失败')
        return replace(self,target)
    monkeypatch.setattr(Path,'replace',fail_pointer)
    assert not publisher.refresh()
    assert publisher.current_version()==old and publisher.view()['value']==1


def test_config_rejects_public_network_and_invalid_port(tmp_path):
    from app.lan_publication import validate_config
    assert validate_config(config(tmp_path))['port']==8765
    for values in [{'allowed_subnets':['0.0.0.0/0']},{'allowed_subnets':['8.8.8.0/24']},{'port':True},{'port':80},{'refresh_seconds':0}]:
        with pytest.raises(ValueError):validate_config({**config(tmp_path),**values})


def test_automation_status_failure_before_commit_keeps_previous_view(tmp_path):
    from app.lan_publication import SnapshotPublisher
    publisher=SnapshotPublisher(tmp_path,config(tmp_path),builder=lambda:{'value':1},automation_reader=lambda:{})
    assert publisher.refresh();previous=publisher.current_version()
    publisher.builder=lambda:{'value':2}
    def failed():raise OSError('状态来源暂不可读')
    publisher.automation_reader=failed
    assert not publisher.refresh()
    assert publisher.current_version()==previous and publisher.view()['value']==1


@pytest.mark.parametrize('broken',[b'',b'PK\x03\x04truncated'])
def test_partial_workbook_never_replaces_valid_published_download(tmp_path,broken):
    from app.lan_publication import SnapshotPublisher
    publisher=SnapshotPublisher(tmp_path,config(tmp_path),builder=lambda:{'value':1,'assessment':assessment()},automation_reader=lambda:{})
    assert publisher.refresh();old=publisher.current_version();original=publisher.download(old).read_bytes()
    invalid=SnapshotPublisher(tmp_path,config(tmp_path),builder=lambda:{'value':2,'assessment':assessment()},automation_reader=lambda:{},workbook_builder=lambda _:broken)
    assert not invalid.refresh()
    assert invalid.current_version()==old and invalid.download(old).read_bytes()==original
    assert invalid.status()['error']
