"""构建项目根目录的本地启动程序；不打包业务数据、配置密钥或核对资料。"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import argparse

parser=argparse.ArgumentParser(description='构建本地看板EXE')
parser.add_argument('--build-only',action='store_true',help='仅生成候选包，保持正在运行的根目录程序；验收后再替换')
options=parser.parse_args()

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / '构建暂存' / '本地看板'
BUILD.mkdir(parents=True, exist_ok=True)
resources = tempfile.TemporaryDirectory(prefix='前端发布资源_', dir=BUILD)
frontend = Path(resources.name) / 'frontend'
shutil.copytree(ROOT / 'frontend', frontend, ignore=shutil.ignore_patterns('tests', '__pycache__'))
args = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--onefile', '--windowed',
        '--name', '启动看板', '--distpath', str(BUILD / 'dist'), '--workpath', str(BUILD / 'build'),
        '--specpath', str(BUILD), '--paths', str(ROOT), '--add-data', str(frontend) + ';frontend',
        '--exclude-module', 'pytest', '--exclude-module', 'IPython', '--exclude-module', 'matplotlib',
        '--exclude-module', 'pandas', str(ROOT / 'run_dashboard.py')]
for filename in ('shortage.py', 'inputs.py', 'xlsx_reader.py','timeliness.py','shipping_payment.py','procurement.py','refund.py','order_inputs.py','source_files.py','monthly_shortage.py','monthly_worker.py','monthly_workflow.py','monthly_cohort.py','monthly_comparison.py','remote_sources.py','dm_downloads.py','monthly_orders.py','monthly_order_run.py','monthly_order_source.py','monthly_order_batches.py','monthly_late_basis.py','monthly_feedback.py','monthly_review_shortage.py','monthly_reports.py','cohort_aliases.py','logic_review.py','score_adjustments.py','shortage_revocations.py','score_api.py','score_monthly.py','scoring_policy.py','supplier_score.py','score_facts.py','supplier_directory.py','pickup_history.py','assessment_rules.py','presentation.py','assessment_data.py','automation.py','storage.py'):
    args[args.index(str(ROOT / 'run_dashboard.py')):args.index(str(ROOT / 'run_dashboard.py'))] = [
        '--add-data', str(ROOT / 'app' / filename) + ';app']
try:
    subprocess.run(args, cwd=ROOT, check=True)
finally:
    resources.cleanup()
target = ROOT / '启动看板.exe'
if options.build_only:
    target=BUILD / 'dist' / '启动看板.exe'
else:
    shutil.copy2(BUILD / 'dist' / '启动看板.exe', target)
print(f'已生成：{target}（{target.stat().st_size:,}字节）')
