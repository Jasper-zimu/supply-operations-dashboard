import sqlite3

import pytest

from app.storage import ResultStore


def source(owner):
    return {'供应商': '供应商一', '负责人': owner}


def test_history_keeps_original_owner_after_new_mapping_and_restart(tmp_path):
    path = tmp_path / 'results.sqlite3'
    store = ResultStore(path)
    original_mapping = store.save_mapping(source('甲'))
    version = store.save_result('shortage', '2026-10-22', {'rate': 0.25}, original_mapping, 'rules-1', {'plan': 'sha256-a'})
    store.save_mapping(source('乙'))
    saved = ResultStore(path).get_result('shortage', '2026-10-22')
    assert saved['id'] == version
    assert saved['mapping']['负责人'] == '甲'
    assert saved['data'] == {'rate': 0.25}


def test_correction_is_separate_and_original_stays_readable(tmp_path):
    store = ResultStore(tmp_path / 'results.sqlite3')
    mapping = store.save_mapping(source('甲'))
    original = store.save_result('shortage', '2026-10-22', {'n': 1}, mapping, 'r1', {})
    correction = store.save_result('shortage', '2026-10-22', {'n': 2}, mapping, 'r2', {}, correction=True)
    assert original != correction
    assert store.get_result('shortage', '2026-10-22')['data']['n'] == 1
    assert store.get_result('shortage', '2026-10-22', correction)['data']['n'] == 2
    assert store.get_result('shortage', '2026-10-22', correction)['corrects'] == original


def test_accidental_duplicate_and_failed_save_leave_history_unchanged(tmp_path):
    store = ResultStore(tmp_path / 'results.sqlite3')
    mapping = store.save_mapping(source('甲'))
    original = store.save_result('shortage', '2026-10-22', {'n': 1}, mapping, 'r1', {})
    with pytest.raises(ValueError, match='更正'):
        store.save_result('shortage', '2026-10-22', {'n': 3}, mapping, 'r2', {})
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        store.save_result('shortage', '2026-10-23', {'n': 2}, 'missing-mapping', 'r1', {})
    assert store.get_result('shortage', '2026-10-22')['id'] == original
    assert store.get_result('shortage', '2026-10-23') is None


def test_p0_reupload_keeps_text_codes_and_original_result_reference(tmp_path):
    store = ResultStore(tmp_path / 'results.sqlite3')
    p0_v1 = store.save_p0('2026-10', ['001234567890123456789', '2', '2'], 'source-a')
    mapping = store.save_mapping(source('甲'))
    result = store.save_result('shortage', '2026-10-22', {}, mapping, 'r1', {}, p0_version=p0_v1)
    p0_v2 = store.save_p0('2026-10', ['3'], 'source-b')
    assert p0_v1 != p0_v2
    assert store.get_p0(p0_v1)['skus'] == ['001234567890123456789', '2']
    assert store.get_result('shortage', '2026-10-22', result)['p0_version'] == p0_v1
    with pytest.raises(ValueError):
        store.save_p0('2026-10', ['1.23E+17'], 'invalid')


def test_database_rejects_history_mutation(tmp_path):
    path = tmp_path / 'results.sqlite3'
    store = ResultStore(path)
    mapping = store.save_mapping(source('甲'))
    store.save_result('shortage', '2026-10-22', {}, mapping, 'r1', {})
    with sqlite3.connect(path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE mappings SET payload='{}'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('DELETE FROM results')
