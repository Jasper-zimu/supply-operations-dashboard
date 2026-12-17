from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from app.backup import create_backup, verify_backup, restore_backup


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        (self.source / 'jobs' / 'j1').mkdir(parents=True)
        self.detail = self.source / 'jobs' / 'j1' / 'detail.json'
        self.detail.write_text('{"rows":[1,2]}', encoding='utf-8')
        self.raw = self.source / 'monthly_preparation' / 'raw.xlsx'
        self.raw.parent.mkdir()
        self.raw.write_bytes(b'raw source')
        (self.source / 'automation').mkdir()
        self.settings = self.source / 'automation' / 'settings.json'
        self.settings.write_text('{"enabled":true,"start_time":"08:30"}', encoding='utf-8')
        self.payload = json.dumps({'detail_path': str(self.detail), 'source': str(self.raw)}, ensure_ascii=False)
        with closing(sqlite3.connect(self.source / 'results.sqlite3')) as c:
            c.execute('CREATE TABLE records(payload TEXT)')
            c.execute('INSERT INTO records VALUES (?)', (self.payload,))
            c.commit()
        self.backup = self.root / 'backup'

    def test_round_trip_preserves_payload_disables_only_restored_automation(self):
        events = []
        create_backup(self.source, self.backup, events.append)
        manifest = verify_backup(self.backup)
        self.assertEqual(len(manifest['files']), 4)
        self.assertTrue(events)
        target = self.root / 'restored'
        restore_backup(self.backup, target)
        self.assertEqual((target / 'jobs/j1/detail.json').read_bytes(), self.detail.read_bytes())
        self.assertEqual((target / 'monthly_preparation/raw.xlsx').read_bytes(), b'raw source')
        self.assertFalse(json.loads((target / 'automation/settings.json').read_text())['enabled'])
        self.assertTrue(json.loads(self.settings.read_text())['enabled'])
        self.assertEqual((target / 'restore_record' / 'automation_settings_original.json').read_bytes(), self.settings.read_bytes())
        with closing(sqlite3.connect(target / 'results.sqlite3')) as c:
            self.assertEqual(c.execute('SELECT payload FROM records').fetchone()[0], self.payload)
        self.assertEqual(hashlib.sha256((target / 'results.sqlite3').read_bytes()).hexdigest(),
                         hashlib.sha256((self.backup / 'data/results.sqlite3').read_bytes()).hexdigest())
        verify_backup(self.backup)
        with self.assertRaises(ValueError):
            restore_backup(self.backup, target)

    def test_progress_reports_preflight_and_reference_scan(self):
        events = []
        create_backup(self.source, self.backup, events.append)
        stages = {event['stage'] for event in events}
        self.assertTrue({'preflight', 'references', 'complete'} <= stages)

    def test_p0_supplement_and_tagged_facts_survive_backup_restore(self):
        folder=self.source/'p0_supplements';folder.mkdir()
        (folder/'result.json').write_text('{"p0_version":"november"}',encoding='utf-8')
        (folder/'facts.parquet').write_bytes(b'p0 tagged facts')
        create_backup(self.source,self.backup)
        target=self.root/'restored'
        restore_backup(self.backup,target)
        self.assertEqual((target/'p0_supplements/result.json').read_bytes(),(folder/'result.json').read_bytes())
        self.assertEqual((target/'p0_supplements/facts.parquet').read_bytes(),b'p0 tagged facts')

    def test_rebuildable_export_reference_is_recorded(self):
        with closing(sqlite3.connect(self.source / 'results.sqlite3')) as conn:
            conn.execute('INSERT INTO records VALUES (?)', (json.dumps({'path': str(self.source / 'detail_exports/task/export.xlsx')}),))
            conn.commit()
        manifest = create_backup(self.source, self.backup)
        self.assertIn('detail_exports/task/export.xlsx', manifest['excluded_runtime_references'])
        (self.backup / 'data/extra.txt').write_text('unexpected')
        with self.assertRaises(ValueError):
            verify_backup(self.backup)

    def test_tampering_and_extra_files_rejected(self):
        create_backup(self.source, self.backup)
        (self.backup / 'data/jobs/j1/detail.json').write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            verify_backup(self.backup)
        with self.assertRaises(ValueError):
            restore_backup(self.backup, self.root / 'bad_restore')
        self.assertFalse((self.root / 'bad_restore').exists())

    def test_traversal_and_nested_targets_rejected(self):
        with self.assertRaises(ValueError):
            create_backup(self.source, self.source / 'backup')
        create_backup(self.source, self.backup)
        path = self.backup / 'manifest.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        data['files'][0]['path'] = '../outside'
        path.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaises(ValueError):
            verify_backup(self.backup)

    def test_missing_reference_rejected_without_success_manifest(self):
        self.detail.unlink()
        events = []
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup, events.append)
        self.assertFalse((self.backup / 'manifest.json').exists())
        self.assertFalse(self.backup.exists())
        self.assertFalse(any(event['stage'] == 'copy' for event in events))

    def test_source_change_rejected_without_success_manifest(self):
        changed = False
        def change(event):
            nonlocal changed
            if event['stage'] == 'copy' and not changed:
                self.raw.write_bytes(b'changed during backup')
                changed = True
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup, change)
        self.assertTrue(changed)
        self.assertFalse((self.backup / 'manifest.json').exists())

    def test_credentials_runtime_and_unselected_roots_excluded(self):
        for name in ('jobs/j1/credentials.json', 'jobs/j1/id_rsa', 'jobs/j1/access.pem',
                     'monthly_workflow/2026-10/workers/worker.json',
                     'monthly_workflow/2026-10/workers/id.progress.json', 'jobs/j1/file.part',
                     'jobs/j1/ssh.log', 'exports/table.xlsx', '备份/old.txt',
                     'jobs/j1/test_data/example.json'):
            p = self.source / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('must not copy')
        manifest = create_backup(self.source, self.backup)
        self.assertEqual(len(manifest['files']), 4)
        self.assertFalse((self.backup / 'data/jobs/j1/credentials.json').exists())

    def test_persistent_checkpoints_and_archived_engines_survive(self):
        checkpoint = {'completed_days': {f'2026-10-{day:02}': {'complete': True} for day in range(1, 32)}}
        persistent = {
            'monthly_preparation/2026-10/shortage_progress.json': json.dumps(checkpoint).encode(),
            'monthly_preparation/2026-10/locked_engines/abc/app/monthly_worker.py': b'# archived worker engine',
            'monthly_preparation/2026-10/locked_engines/abc/app/credential_reader.py': b'# archived credential reader',
            'monthly_reports/2026-10/progress_evidence.json': b'{"complete":true}',
            'jobs/j1/worker.json': b'{"saved":true}',
            'jobs/j1/progress.json': b'{"completed":true}',
            'snapshots/testimony.json': b'{"saved":true}',
            'snapshots/business_token_count.json': b'{"count":10}',
        }
        for name, content in persistent.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        runtime = self.source / 'monthly_workflow/2026-10/workers/abc.progress.json'
        runtime.parent.mkdir(parents=True)
        runtime.write_text('{"heartbeat":1}')
        manifest = create_backup(self.source, self.backup)
        target = self.root / 'restored'
        restore_backup(self.backup, target)
        for name, content in persistent.items():
            self.assertEqual((target / name).read_bytes(), content, name)
        restored_checkpoint = json.loads((target / 'monthly_preparation/2026-10/shortage_progress.json').read_text())
        self.assertEqual(len(restored_checkpoint['completed_days']), 31)
        self.assertFalse((target / 'monthly_workflow/2026-10/workers').exists())
        self.assertEqual(len(manifest['files']), 4 + len(persistent))

    def test_missing_database_and_existing_target_rejected(self):
        (self.source / 'results.sqlite3').unlink()
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup)
        self.assertFalse((self.backup / 'manifest.json').exists())

    def test_wal_commits_are_captured(self):
        with closing(sqlite3.connect(self.source / 'results.sqlite3')) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('INSERT INTO records VALUES (?)', ('wal value',))
            conn.commit()
            create_backup(self.source, self.backup)
        with closing(sqlite3.connect(self.backup / 'data/results.sqlite3')) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM records').fetchone()[0], 2)

    def _legacy_dependencies(self):
        folder = self.source / '自动化候选验收_20261029'
        folder.mkdir()
        files = {'entry.json': json.dumps({'next': str(folder / 'nested.json')}).encode(),
                 'nested.json': json.dumps({'paths': [str(folder / 'detail.parquet'), str(folder / 'SRM.xlsx')]}).encode(),
                 'detail.parquet': b'PAR1examplePAR1', 'SRM.xlsx': b'xlsx example'}
        for name, content in files.items():
            (folder / name).write_bytes(content)
        (folder / 'unreferenced.xlsx').write_bytes(b'must not copy')
        with closing(sqlite3.connect(self.source / 'results.sqlite3')) as conn:
            conn.execute('INSERT INTO records VALUES (?)', (json.dumps({'path': str(folder / 'entry.json')}),))
            conn.commit()
        return folder, files

    def test_referenced_dependencies_outside_default_roots_are_closed(self):
        folder, files = self._legacy_dependencies()
        manifest = create_backup(self.source, self.backup)
        target = self.root / 'restored'
        restore_backup(self.backup, target)
        for name, content in files.items():
            self.assertEqual((target / folder.name / name).read_bytes(), content)
        self.assertFalse((target / folder.name / 'unreferenced.xlsx').exists())
        self.assertEqual(len(manifest['files']), 8)

    def test_missing_recursive_dependency_fails_before_copy(self):
        folder, _ = self._legacy_dependencies()
        (folder / 'detail.parquet').unlink()
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup)
        self.assertFalse(self.backup.exists())

    def test_extended_dependency_source_change_rejected(self):
        folder, _ = self._legacy_dependencies()
        changed = False
        def change(event):
            nonlocal changed
            if event['stage'] == 'copy' and not changed:
                (folder / 'detail.parquet').write_bytes(b'changed outside default roots')
                changed = True
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup, change)
        self.assertTrue(changed)
        self.assertFalse((self.backup / 'manifest.json').exists())

    def test_extended_json_credentials_rejected_before_copy(self):
        folder, _ = self._legacy_dependencies()
        (folder / 'nested.json').write_text('{"AccessKeySecret":"sensitive"}')
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup)
        self.assertFalse(self.backup.exists())

    def test_nested_sqlite_nonempty_wal_rejected_before_copy(self):
        nested = self.source / 'monthly_preparation/facts.sqlite3'
        events = []
        with closing(sqlite3.connect(nested)) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE facts(value TEXT)')
            conn.execute("INSERT INTO facts VALUES ('first')")
            conn.commit()
            with self.assertRaisesRegex(ValueError, '非空WAL'):
                create_backup(self.source, self.backup, events.append)
        self.assertFalse(self.backup.exists())
        self.assertFalse(any(event['stage'] == 'copy' for event in events))

    def test_credential_fields_in_innocent_json_fail_closed(self):
        (self.source / 'jobs/j1/config.json').write_text('{"AccessKeySecret":"sensitive"}')
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup)
        self.assertFalse((self.backup / 'manifest.json').exists())
        self.assertFalse((self.backup / 'data/jobs/j1/config.json').exists())

    def _published_fact(self):
        from app.monthly_shortage import _facts_hash, _write_receipt, VERSION
        from app.storage import encode
        path = self.source / 'monthly_preparation/2026-10/neutral_shortage/engine/2026-10-01.sqlite3'
        path.parent.mkdir(parents=True)
        spec = {'version': VERSION, 'business_date': '2026-10-01'}
        signature = hashlib.sha256(encode(spec).encode()).hexdigest()
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript('CREATE TABLE facts(kind TEXT,raw_supplier TEXT,sku TEXT,p0 INTEGER,evidence TEXT);CREATE TABLE metadata(payload TEXT);')
            conn.execute("INSERT INTO facts VALUES ('supply','supplier','123',0,'{}')")
            meta = dict(**spec, input_spec=spec, signature=signature, content_sha256=_facts_hash(conn),
                        counts={'supply': 1, 'shortage': 0, 'batch': 0, 'merchant': 0})
            conn.execute('INSERT INTO metadata VALUES (?)', (encode(meta),))
            conn.commit()
        _write_receipt(path, signature)
        return path

    def test_published_fact_and_receipt_remain_reusable_after_restore(self):
        from app.monthly_shortage import _read
        path = self._published_fact()
        original = path.read_bytes()
        manifest = create_backup(self.source, self.backup)
        relative = path.relative_to(self.source).as_posix()
        entry = next(item for item in manifest['files'] if item['path'] == relative)
        self.assertEqual(entry['kind'], 'sqlite_immutable')
        self.assertEqual((self.backup / 'data' / relative).read_bytes(), original)
        target = self.root / 'restored'
        restore_backup(self.backup, target)
        restored = target / relative
        receipt = json.loads(Path(str(restored) + '.receipt.json').read_text())
        self.assertEqual(hashlib.sha256(restored.read_bytes()).hexdigest(), receipt['sha256'])
        self.assertEqual(_read(restored)['counts']['supply'], 1)

    def test_published_fact_invalid_receipt_or_nonempty_wal_rejected(self):
        path = self._published_fact()
        Path(str(path) + '.receipt.json').write_text('{"sha256":"wrong"}')
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup)
        self.assertFalse((self.backup / 'manifest.json').exists())

    def test_partition_fingerprint_mtime_remains_valid_after_restore(self):
        from app.inputs import fingerprint
        from app.storage import encode
        from app.monthly_order_source import _validated_database
        path = self.source / 'monthly_preparation/partition.sqlite3'
        meta = {'signature': 'partition-signature'}
        meta['certificate_sha256'] = hashlib.sha256(encode(meta).encode()).hexdigest()
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE metadata(payload TEXT)')
            conn.execute('INSERT INTO metadata VALUES (?)', (encode(meta),))
            conn.commit()
        import os
        os.utime(path, ns=(1700000000123456700, 1700000000123456700))
        proof = fingerprint(path, 'monthly_partition')
        view = self.source / 'monthly_preparation/view.json'
        view.write_text(encode({'database': proof, 'signature': meta['signature']}))
        original_view = view.read_bytes()
        create_backup(self.source, self.backup)
        target = self.root / 'restored'
        restore_backup(self.backup, target)
        restored = target / path.relative_to(self.source)
        self.assertEqual(_validated_database(str(restored), proof['size'], proof['mtime_ns'],
                         proof['sha256'], meta['signature']), meta)
        self.assertEqual((target / view.relative_to(self.source)).read_bytes(), original_view)
        self.assertEqual((target / view.relative_to(self.source)).stat().st_mtime_ns, view.stat().st_mtime_ns)

    def test_refresh_old_online_backup_preserves_source_fact_and_mtimes(self):
        from app.backup import refresh_immutable_facts, _sqlite_backup
        path = self._published_fact()
        manifest = create_backup(self.source, self.backup)
        relative = path.relative_to(self.source).as_posix()
        _sqlite_backup(path, self.backup / 'data' / relative)
        for entry in manifest['files']:
            entry.pop('mtime_ns', None)
            if entry['path'] == relative:
                entry['kind'] = 'sqlite'
                raw = (self.backup / 'data' / relative).read_bytes()
                entry.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        (self.backup / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        old_raw = self.raw.read_bytes()
        updated = refresh_immutable_facts(self.source, self.backup)
        self.assertEqual((self.backup / 'data' / relative).read_bytes(), path.read_bytes())
        self.assertEqual(self.raw.read_bytes(), old_raw)
        self.assertEqual((self.backup / 'data/monthly_preparation/raw.xlsx').stat().st_mtime_ns, self.raw.stat().st_mtime_ns)
        self.assertEqual(next(e for e in updated['files'] if e['path'] == relative)['kind'], 'sqlite_immutable')
        verify_backup(self.backup)
        restore_backup(self.backup, self.root / 'restored')

    def _unpublished_shortage_temp(self):
        path = self.source / 'monthly_preparation/2026-10/neutral_shortage/engine/tmpunused.sqlite3'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'invalid uncommitted temporary SQLite')
        Path(str(path) + '-journal').write_bytes(b'rollback journal')
        return path

    def test_unpublished_damaged_shortage_temp_is_not_backed_up(self):
        temp = self._unpublished_shortage_temp()
        manifest = create_backup(self.source, self.backup)
        self.assertEqual(len(manifest['files']), 4)
        self.assertFalse((self.backup / 'data' / temp.relative_to(self.source)).exists())
        self.assertTrue(temp.exists())
        verify_backup(self.backup)

    def test_formal_reference_to_unpublished_temp_fails_closed(self):
        temp = self._unpublished_shortage_temp()
        with closing(sqlite3.connect(self.source / 'results.sqlite3')) as conn:
            conn.execute('INSERT INTO records VALUES (?)', (json.dumps({'path': str(temp)}),))
            conn.commit()
        with self.assertRaisesRegex(ValueError, '未发布临时产物'):
            create_backup(self.source, self.backup)
        self.assertFalse(self.backup.exists())
        self.assertTrue(temp.exists())

    def test_referenced_dotenv_credentials_are_excluded_without_content(self):
        folder = self.source / 'legacy'
        folder.mkdir()
        references = []
        fake = 'FAKE_ONLY_FOR_TEST'
        for name in ('.env', '.env.production', '.ENV.local'):
            path = folder / name
            path.write_text('OSS_ACCESS_KEY_SECRET=' + fake)
            references.append(str(path))
        with closing(sqlite3.connect(self.source / 'results.sqlite3')) as conn:
            conn.execute('INSERT INTO records VALUES (?)', (json.dumps({'paths': references}),))
            conn.commit()
        manifest = create_backup(self.source, self.backup)
        self.assertEqual(len(manifest['files']), 4)
        self.assertFalse((self.backup / 'data/legacy').exists())
        self.assertEqual(set(manifest['excluded_runtime_references']),
                         {'legacy/.env', 'legacy/.env.production', 'legacy/.ENV.local'})
        self.assertNotIn(fake, (self.backup / 'manifest.json').read_text(encoding='utf-8'))
        verify_backup(self.backup)

    def test_external_junction_reference_is_recorded_without_copy(self):
        import os
        import subprocess
        if os.name != 'nt':
            self.skipTest('仅Windows目录联接')
        external = self.root / 'external'
        external.mkdir()
        (external / 'file.xlsx').write_bytes(b'external source')
        link = self.root / 'external_link'
        result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(external)], capture_output=True)
        if result.returncode:
            self.skipTest('无法创建目录联接')
        referenced = str(link / 'file.xlsx')
        try:
            with closing(sqlite3.connect(self.source / 'results.sqlite3')) as conn:
                conn.execute('INSERT INTO records VALUES (?)', (json.dumps({'path': referenced}),))
                conn.commit()
            manifest = create_backup(self.source, self.backup)
            self.assertIn(referenced, manifest['external_references'])
            self.assertEqual(len(manifest['files']), 4)
            self.assertEqual(manifest['referenced_dependencies'], [])
        finally:
            link.rmdir()

    def test_windows_junction_rejected(self):
        import os
        import subprocess
        if os.name != 'nt':
            self.skipTest('仅Windows目录联接')
        link = self.source / 'jobs/linked'
        result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(self.raw.parent)], capture_output=True)
        if result.returncode:
            self.skipTest('无法创建目录联接')
        try:
            with self.assertRaises(ValueError):
                create_backup(self.source, self.backup)
        finally:
            link.rmdir()

    def test_symlinks_rejected(self):
        link = self.source / 'jobs' / 'linked.json'
        try:
            link.symlink_to(self.detail)
        except OSError:
            self.skipTest('当前系统没有创建符号链接权限')
        with self.assertRaises(ValueError):
            create_backup(self.source, self.backup)


if __name__ == '__main__':
    unittest.main()
