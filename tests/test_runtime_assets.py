"""运行临时目录被清理后网页仍可访问，且启动时不复用损坏资源。"""
import shutil
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.server import create_app


def prepare(source, data):
    from app.runtime_assets import prepare_frontend
    return prepare_frontend(source, data)


def source_files(tmp_path):
    source = tmp_path / '临时解压' / 'frontend'
    source.mkdir(parents=True)
    (source / 'index.html').write_text('<h1>看板</h1><script src="app.js"></script>__API_TOKEN__', encoding='utf-8')
    (source / 'app.js').write_text('window.loaded=true;', encoding='utf-8')
    return source


def test_pages_survive_deletion_of_extracted_frontend(tmp_path):
    source = source_files(tmp_path)
    prepared = prepare(source, tmp_path / 'data')
    app = create_app(tmp_path / 'data', prepared)
    assert source.resolve().is_relative_to(tmp_path.resolve())
    shutil.rmtree(source)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        page = client.get('/')
        assert page.status_code == 200 and '<h1>看板</h1>' in page.text
        assert '__API_TOKEN__' not in page.text
        assert client.get('/app.js').text == 'window.loaded=true;'


def test_corrupt_persistent_assets_are_repaired_from_release(tmp_path):
    source = source_files(tmp_path)
    prepared = prepare(source, tmp_path / 'data')
    (prepared / 'app.js').write_text('broken', encoding='utf-8')
    (prepared / 'index.html').unlink()
    again = prepare(source, tmp_path / 'data')
    assert (again / 'app.js').read_text(encoding='utf-8') == 'window.loaded=true;'
    assert '<h1>看板</h1>' in (again / 'index.html').read_text(encoding='utf-8')


def test_new_release_keeps_previous_version_available(tmp_path):
    source = source_files(tmp_path)
    first = prepare(source, tmp_path / 'data')
    (source / 'app.js').write_text('window.version=2;', encoding='utf-8')
    second = prepare(source, tmp_path / 'data')
    assert first != second
    assert (first / 'app.js').read_text(encoding='utf-8') == 'window.loaded=true;'
    assert (second / 'app.js').read_text(encoding='utf-8') == 'window.version=2;'


def test_missing_entry_page_fails_without_publishing_partial_release(tmp_path):
    source = source_files(tmp_path)
    (source / 'index.html').unlink()
    with pytest.raises(ValueError, match='首页'):
        prepare(source, tmp_path / 'data')
    assert not list((tmp_path / 'data').rglob('发布清单.json'))


def test_excludes_test_assets_and_preserves_nested_release_resources(tmp_path):
    source = source_files(tmp_path)
    (source / 'tests').mkdir();(source / 'tests' / 'debug.js').write_text('test', encoding='utf-8')
    (source / 'assets').mkdir();(source / 'assets' / 'theme.css').write_text('body{color:red}', encoding='utf-8')
    prepared = prepare(source, tmp_path / 'data')
    assert not (prepared / 'tests').exists()
    assert (prepared / 'assets' / 'theme.css').read_text(encoding='utf-8') == 'body{color:red}'
