"""持久日自动化编排；成功日跳过，来源等待重试，计算失败由用户重试。"""
from datetime import date,datetime,time as Time,timedelta,timezone
import json
from pathlib import Path
import re
import shutil
import threading
import time
from .inputs import fingerprint
from .storage import now,encode

METRICS=('timeliness','shortage','procurement','refund')
FIRST_DAY='2026-10-29'


def shanghai_clock(value=None):
    return (value or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=8)))


def dashboard_business_dates(day):
    day=date.fromisoformat(day)
    return {k:(day-timedelta(days=v)).isoformat() for k,v in {'shortage':1,'timeliness':3,'procurement':1,'refund':30}.items()}


class AutomationManager:
    def __init__(self,store,jobs,data_dir,source_factory=None):
        self.store=store;self.jobs=jobs;self.folder=Path(data_dir)/'automation';self.folder.mkdir(parents=True,exist_ok=True)
        self.settings_file=self.folder/'settings.json';self.source_factory=source_factory
        self.stop_event=threading.Event();self.lock=threading.Lock();self.worker=None;self.thread=None;self.last_error=''
        with self.store.connect() as c:c.execute('''CREATE TABLE IF NOT EXISTS automation_runs(
            dashboard_date TEXT NOT NULL,metric TEXT NOT NULL,payload TEXT NOT NULL,updated_at TEXT NOT NULL,
            PRIMARY KEY(dashboard_date,metric))''')
        self.config=self._load_settings()

    def _load_settings(self):
        if self.settings_file.is_file():return json.loads(self.settings_file.read_text(encoding='utf-8'))
        rules=''
        for r in sorted(self.store.list_results(),key=lambda x:(x['business_date'],x['revision']),reverse=True):
            if r['metric']!='shortage':continue
            obj=self.store.get_result('shortage',r['business_date'],r['id'])
            rules=next((x['path'] for x in obj['data'].get('provenance',{}).get('files',[]) if x.get('role')=='rules'),'')
            if rules:break
        return dict(enabled=False,start_date=max(FIRST_DAY,shanghai_clock().date().isoformat()),start_time='08:30',
                    retry_minutes=15,workbench_root=str(Path.home() / 'Documents' / '工作台'),rules_path=rules)

    def configure(self,changes):
        allowed={'enabled','start_date','start_time','retry_minutes','workbench_root','rules_path'}
        if not isinstance(changes,dict) or set(changes)-allowed:raise ValueError('自动更新配置字段无效，不接收任何密钥')
        config={**self.config,**changes}
        if not isinstance(config['enabled'],bool):raise ValueError('启用状态必须为布尔值')
        if not isinstance(config['start_date'],str) or config['start_date']<FIRST_DAY:raise ValueError('自动更新仅处理2026-10-29起的新日期')
        date.fromisoformat(config['start_date'])
        if not isinstance(config['start_time'],str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',config['start_time']):raise ValueError('开始时间应为HH:MM')
        if isinstance(config['retry_minutes'],bool) or not isinstance(config['retry_minutes'],int) or not 5<=config['retry_minutes']<=120:raise ValueError('重试间隔应为5至120分钟')
        for field in ('workbench_root','rules_path'):
            if not isinstance(config[field],str):raise ValueError('来源路径必须为文本')
        if config['enabled']:
            if not (Path(config['workbench_root'])/'workbench_config.json').is_file():raise ValueError('指定工作台目录没有可读取的配置')
            from .shortage import load_rules
            rules=Path(config['rules_path'])
            if not rules.is_absolute() or not rules.is_file():raise ValueError('请指定可读取的已确认关键词规则Excel')
            load_rules(rules)
            digest=fingerprint(rules,'rules')['sha256'];locked=self.folder/'rules'/digest/rules.name
            locked.parent.mkdir(parents=True,exist_ok=True)
            if rules.resolve()!=locked.resolve():shutil.copy2(rules,locked)
            config['rules_path']=str(locked.resolve())
        tmp=self.settings_file.with_suffix('.tmp');tmp.write_text(encode(config),encoding='utf-8');tmp.replace(self.settings_file)
        self.config=config
        return self.status()

    def _put(self,day,metric,**changes):
        with self.store.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT payload FROM automation_runs WHERE dashboard_date=? AND metric=?',(day,metric)).fetchone()
            data=json.loads(row['payload']) if row else dict(dashboard_date=day,metric=metric,attempts=0)
            data.update(changes);data['updated_at']=now()
            c.execute('INSERT INTO automation_runs VALUES (?,?,?,?) ON CONFLICT(dashboard_date,metric) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',(day,metric,encode(data),data['updated_at']))
        return data

    def _runs(self):
        with self.store.connect() as c:rows=c.execute('SELECT payload FROM automation_runs ORDER BY dashboard_date DESC,metric LIMIT 200').fetchall()
        output=[]
        for row in rows:
            data=json.loads(row['payload'])
            if data.get('job_id'):
                job=self.jobs.get(data['job_id'])
                if job:data.update(status=job['status'],progress=job.get('error') or job.get('progress') or '',result_id=job.get('result_id'))
            output.append(data)
        return output

    def _get_run(self,day,metric):
        with self.store.connect() as c:row=c.execute('SELECT payload FROM automation_runs WHERE dashboard_date=? AND metric=?',(day,metric)).fetchone()
        if not row:return {}
        data=json.loads(row['payload'])
        if data.get('job_id'):
            job=self.jobs.get(data['job_id'])
            if job:data.update(status=job['status'],progress=job.get('error') or job.get('progress') or '')
        return data

    def status(self):
        return dict(config=dict(self.config),busy=self.lock.locked(),runs=self._runs(),last_error=self.last_error,
                    clock=shanghai_clock().isoformat(),scheduler_alive=bool(self.thread and self.thread.is_alive()))

    def retry(self,day,metric):
        if metric not in METRICS or day<self.config['start_date'] or day>shanghai_clock().date().isoformat():raise ValueError('只能重试激活日起已到期日期')
        current=self._get_run(day,metric)
        if not current or current['status'] not in ('failed','interrupted','waiting'):raise ValueError('该项不需要重试，成功或进行中的结果不会重算')
        self._put(day,metric,status='waiting',job_id=None,progress='已请求重试')

    def run_once(self,today=None):
        today=today or shanghai_clock().date().isoformat()
        if today<self.config['start_date']:return
        if not self.lock.acquire(blocking=False):return
        try:
            if self.source_factory:factory=self.source_factory
            else:
                from .remote_sources import RemoteSources
                factory=RemoteSources
            config=dict(self.config);remote=factory(config,self.folder/'sources');day=date.fromisoformat(config['start_date']);end=date.fromisoformat(today)
            while day<=end and not self.stop_event.is_set():
                dt=day.isoformat();business=dashboard_business_dates(dt)
                for metric in METRICS:
                    if self.stop_event.is_set():return
                    old=self._get_run(dt,metric)
                    if self.store.get_result(metric,business[metric]):
                        self._put(dt,metric,status='skipped',job_id=None,progress='已有保存结果，跳过计算');continue
                    if old.get('status') in ('queued','running','failed','interrupted'):continue
                    with self.store.connect() as c:queued=c.execute("SELECT * FROM jobs WHERE status IN ('queued','running')").fetchall()
                    existing=next((dict(r) for r in queued if (obj:=json.loads(r['inputs'])).get('metric','shortage')==metric and obj.get('business_date')==business[metric]),None)
                    if existing:
                        self._put(dt,metric,status=existing['status'],job_id=existing['id'],progress='复用在途任务');continue
                    def progress(message):self._put(dt,metric,status='preparing',progress=message)
                    self._put(dt,metric,status='preparing',attempts=old.get('attempts',0)+1,progress='检查并锁定来源')
                    try:
                        inputs=remote.prepare(dt,metric,progress)
                        if self.stop_event.is_set() or (config['enabled'] and not self.config['enabled']):return
                        if self.store.get_result(metric,business[metric]):
                            self._put(dt,metric,status='skipped',job_id=None,progress='准备期间该日期已有结果，跳过');continue
                        available=[p for p in self.store.list_p0() if p['month']==business[metric][:7]]
                        inputs.update(p0_version=available[0]['id'] if available else None,automation_dashboard_date=dt)
                        job=self.jobs.submit(inputs,only_missing=True)
                        if job:self._put(dt,metric,status=job['status'],job_id=job['id'],progress='来源已锁定，等待计算')
                        else:self._put(dt,metric,status='skipped',job_id=None,progress='提交时已有结果，跳过计算')
                    except FileNotFoundError as e:self._put(dt,metric,status='waiting',progress=str(e))
                    except ValueError as e:self._put(dt,metric,status='failed',progress=str(e))
                    except Exception as e:self._put(dt,metric,status='waiting',progress=type(e).__name__+'：来源连接或下载未完成，稍后重试')
                day+=timedelta(days=1)
        finally:self.lock.release()

    def trigger(self):
        if self.worker and self.worker.is_alive():return self.status()
        self.worker=threading.Thread(target=self._safe_run,daemon=True,name='自动来源准备');self.worker.start()
        return self.status()

    def _safe_run(self):
        try:self.run_once();self.last_error=''
        except Exception as e:self.last_error=type(e).__name__+'：自动更新检查未完成，请检查配置和运行记录'

    def start(self):
        def loop():
            last=0
            while not self.stop_event.is_set():
                clock=shanghai_clock()
                if self.config['enabled'] and clock.strftime('%H:%M')>=self.config['start_time'] and time.monotonic()-last>=self.config['retry_minutes']*60:
                    self.trigger();last=time.monotonic()
                self.stop_event.wait(5)
        self.thread=threading.Thread(target=loop,daemon=True,name='日更新检查');self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:self.thread.join(6)
        if self.worker:self.worker.join(2)
