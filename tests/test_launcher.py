import json
import os
from pathlib import Path
import subprocess
import sys
import time
import re
import urllib.request


def test_source_selftest_exits_cleanly_and_releases_temporary_logs(tmp_path):
    root = Path(__file__).resolve().parents[1]
    report = tmp_path / 'selftest.json'
    process = subprocess.run([sys.executable, str(root / 'run_dashboard.py'), '--self-test',
                              '--report-file', str(report)], cwd=root, timeout=40,
                             capture_output=True, text=True, encoding='utf-8',
                             env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    assert process.returncode == 0, process.stderr
    data = json.loads(report.read_text(encoding='utf-8'))
    assert data['passed'] is True
    assert data['connector_modules']['oss2'] and data['connector_modules']['psycopg2']
    assert not Path(data['data_dir']).exists()


def test_duplicate_launch_reuses_live_server_without_reading_locked_byte(tmp_path):
    root = Path(__file__).resolve().parents[1]
    args = [sys.executable, str(root / 'run_dashboard.py'), '--no-browser', '--data-dir', str(tmp_path)]
    process = subprocess.Popen(args, cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = token = None
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                runtime = json.loads((tmp_path / '运行状态.json').read_text(encoding='utf-8'))
                url = runtime['url']
                with urllib.request.urlopen(url, timeout=1) as response:
                    html = response.read().decode('utf-8')
                token = re.search(r'name="dashboard-token"[^>]+content="([^"]+)"', html).group(1)
                break
            except (OSError, ValueError):
                time.sleep(.1)
        assert token
        original_pid = runtime['pid']
        duplicate = subprocess.run(args, cwd=root, capture_output=True, encoding='utf-8', timeout=12,
                                   env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        assert duplicate.returncode == 0, duplicate.stderr
        assert json.loads((tmp_path / '运行状态.json').read_text(encoding='utf-8'))['pid'] == original_pid
    finally:
        if url and token:
            request = urllib.request.Request(url + '/api/shutdown', method='POST', headers={'X-Dashboard-Token': token})
            with urllib.request.urlopen(request, timeout=3):
                pass
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
