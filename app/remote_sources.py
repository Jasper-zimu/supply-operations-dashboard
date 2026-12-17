"""本机配置、DM固定对象下载与SRM只读快照；不记录任何凭据内容。"""
from contextlib import contextmanager
from datetime import date,datetime,timedelta,timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from uuid import uuid4
from zipfile import ZipFile
from .dm_downloads import configured_bucket
from .inputs import fingerprint
from .source_files import LOCAL_PURCHASE_CHANNELS,select_orders,write_merged_manifest


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig')) if Path(path).is_file() else {}


def srm_credentials(root):
    root=Path(root);config=read_json(root/'workbench_config.json')
    daily=read_json(root/'resources/每日清单更新/config.json')
    private=read_json(root/'credentials/user_environment.json')
    def env(*names):
        for name in names:
            value=os.environ.get(name) or private.get(name)
            if value:return str(value)
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER,'Environment') as k:return str(winreg.QueryValueEx(k,name)[0])
            except (ImportError,OSError):pass
        return ''
    pg=daily.get('postgres',{});pg={**pg,'password':env('DAILY_CHECKLIST_POSTGRES_PASSWORD')}
    files=config.get('files',{})
    def path(value):
        p=Path(value).expanduser();return str(p if p.is_absolute() else root/p)
    pg['ssh_private_key']=path(files.get('srm_private_key') or pg.get('ssh_private_key',''))
    ssh=files.get('ssh_executable')
    pg['ssh_executable']=path(ssh) if ssh else shutil.which('ssh')
    if not pg['password'] or not Path(pg['ssh_private_key']).is_file():raise FileNotFoundError('工作台SRM凭据或SSH私钥未就绪')
    return pg


@contextmanager
def srm_connection(config, folder):
    import psycopg2
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    command=[config['ssh_executable'],'-i',config['ssh_private_key'],'-p',str(config.get('ssh_port',22)),
        '-N','-L',f"127.0.0.1:{port}:{config['remote_host']}:{config.get('remote_port',5432)}",
        '-o','BatchMode=yes','-o','ExitOnForwardFailure=yes','-o','ConnectTimeout=12',
        '-o','ServerAliveInterval=30','-o','ServerAliveCountMax=3','-o','StrictHostKeyChecking=accept-new',
        f"{config['ssh_username']}@{config['ssh_host']}"]
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True);process=None;connection=None
    try:
        with (folder/'SSH连接.log').open('ab') as log:
            process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        for _ in range(65):
            if process.poll() is not None:raise ConnectionError('SRM隧道未能建立，请检查本机网络及SSH配置')
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=.2):break
            except OSError:time.sleep(.2)
        else:raise ConnectionError('SRM隧道连接超时')
        connection=psycopg2.connect(host='127.0.0.1',port=port,dbname=config['database'],user=config['username'],
            password=config['password'],connect_timeout=15,options='-c statement_timeout=60000')
        connection.set_session(readonly=True,isolation_level='REPEATABLE READ')
        yield connection
    finally:
        if connection:connection.close()
        if process and process.poll() is None:
            process.terminate()
            try:process.wait(5)
            except subprocess.TimeoutExpired:process.kill();process.wait(5)


class RemoteSources:
    def __init__(self, config, folder, bucket=None, snapshot=None):
        self.config=config;self.folder=Path(folder);self.folder.mkdir(parents=True,exist_ok=True)
        self.bucket=bucket;self.pg=None;self.snapshot=snapshot

    def connect(self):
        if self.bucket is None:
            root = self.config['workbench_root']
            self.pg = srm_credentials(root)
            self.bucket = configured_bucket(root)

    def objects(self, prefix):
        return [dict(key=obj.key, size=obj.size, etag=obj.etag.strip('"'), last_modified=obj.last_modified)
                for obj in self.bucket.objects(prefix) if obj.key.endswith('.xlsx')]

    def acquire(self, obj, progress):
        from oss2.utils import Crc64

        key, etag, size = obj['key'], obj['etag'], obj['size']
        head = self.bucket.head_object(key)
        if head.etag.strip('"') != etag or head.content_length != size:
            raise ConnectionError('下载前源对象已变化，等待重新检查')
        cache_id = sha256((key + '|' + etag).encode()).hexdigest()[:24]
        target = self.folder / 'cache' / cache_id / Path(key).name
        target.parent.mkdir(parents=True, exist_ok=True)
        receipt = target.with_suffix('.source.json')
        saved = read_json(receipt)
        if (target.is_file() and saved.get('key') == key and saved.get('etag') == etag
                and saved.get('size') == size and target.stat().st_size == size
                and saved.get('sha256') == fingerprint(target, 'cache')['sha256']):
            return target, saved
        part = target.with_name(f'{target.name}.{uuid4().hex}.part')
        pending_receipt = part.with_suffix('.source.tmp')
        progress('通过DM下载来源：' + target.name)
        try:
            downloaded = self.bucket.get_object_to_file(key, part, expected_size=size)
            if part.stat().st_size != size:
                raise ConnectionError('DM下载大小不一致')
            crc = Crc64()
            with part.open('rb') as file:
                for block in iter(lambda: file.read(8 * 1024**2), b''):
                    crc.update(block)
            if str(crc.crc) != str(downloaded.crc64):
                raise ConnectionError('DM来源CRC64校验未通过')
            with ZipFile(part) as book:
                if not {'[Content_Types].xml', 'xl/workbook.xml'} <= set(book.namelist()):
                    raise ValueError('下载文件不是完整Excel工作簿')
            after = self.bucket.head_object(key)
            if after.etag.strip('"') != etag or after.content_length != size:
                raise ConnectionError('下载期间源对象变化，等待重新检查')
            evidence = fingerprint(part, 'dm')
            evidence['path'] = str(target.resolve())
            saved = {**obj, **evidence, 'fetched_at': datetime.now(timezone.utc).isoformat()}
            pending_receipt.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding='utf-8')
            part.replace(target)
            pending_receipt.replace(receipt)
            return target, saved
        finally:
            part.unlink(missing_ok=True)
            pending_receipt.unlink(missing_ok=True)

    def mapping(self,day,folder):
        from openpyxl import Workbook
        from psycopg2.extras import RealDictCursor
        from psycopg2 import sql
        if self.snapshot:return self.snapshot(day,folder)
        with srm_connection(self.pg,folder) as connection,connection.cursor(cursor_factory=RealDictCursor) as cursor:
            schema=sql.Identifier(self.pg.get('schema','srm'))
            fields=['supplier_id','version','supplier_no','supplier_name','cooperation_status','deleted','responsible_person','valid_from','valid_to']
            cursor.execute(sql.SQL('SELECT {} FROM {}.srm_supplier_history WHERE valid_from < %s AND (valid_to IS NULL OR valid_to > %s)').format(sql.SQL(',').join(map(sql.Identifier,fields)),schema),
                ((day+timedelta(days=1)).isoformat(),(day-timedelta(days=30)).isoformat()))
            history=[dict(row) for row in cursor.fetchall()]
            cursor.execute(sql.SQL('''SELECT sp.supply_point_name,s.supplier_no,s.supplier_name,s.responsible_person
                FROM {}.srm_supply_point sp LEFT JOIN {}.srm_supplier s ON s.supplier_id=sp.supplier_id
                WHERE sp.status=2 AND sp.deleted=0 ORDER BY sp.supply_point_no''').format(schema,schema))
            points=[dict(row) for row in cursor.fetchall()]
        if not history or not points:raise ValueError('SRM历史或当前关系为空，停止该批次归属更新')
        payload=dict(queried_at=datetime.now(timezone.utc).isoformat(),read_only=True,tables={'srm_supplier_history':history})
        hist=folder/'SRM历史.json';hist.write_text(json.dumps(payload,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
        w=Workbook(write_only=True);s=w.create_sheet('供应商映射');s.append(['供应商名称','代号','所属供应商编码','负责人','合作状态'])
        for row in points:s.append([row['supply_point_name'],row['supplier_name'],row['supplier_no'],row['responsible_person'],'待核查'])
        mapping=folder/'SRM关系快照.xlsx';w.save(mapping)
        return mapping,hist

    def category_master(self,day,progress):
        objects=self.objects(f'hej_master_item/{day:%Y%m}/{day:%d}/')
        if not objects:raise FileNotFoundError('等待考核日商品主档：'+day.isoformat())
        return self.acquire(max(objects,key=lambda o:(o['last_modified'],o['key'])),progress)

    def prepare(self,dashboard_date,metric,progress):
        self.connect();day=date.fromisoformat(dashboard_date)
        delay={'shortage':1,'timeliness':3,'procurement':1,'refund':30}[metric];business=day-timedelta(days=delay)
        folder=self.folder/'batches'/dashboard_date/metric/uuid4().hex;folder.mkdir(parents=True)
        records=[]
        def acquire(obj):
            path,record=self.acquire(obj,progress);records.append(record);return path
        def choose(prefix,first=False):
            objects=self.objects(prefix)
            if not objects:raise FileNotFoundError('等待来源：'+prefix)
            return min(objects,key=lambda o:(o['last_modified'],o['key'])) if first else max(objects,key=lambda o:(o['last_modified'],o['key']))
        inputs=dict(metric=metric,business_date=business.isoformat(),observation_date=dashboard_date,mapping_date=datetime.now().date().isoformat(),correction=False)
        if metric=='shortage':
            old=choose(f'houerjia_scheduler_export/scheduler_daily_plan/{business:%Y%m}/每日计划执行结果{business:%Y%m%d}.xlsx')
            new=choose(f'env/prod/procurementV2Excel/{business:%Y%m}/{business:%d}/plan/')
            inputs['plan_path']=str(write_merged_manifest(acquire(old),acquire(new),folder/f'每日计划执行结果{business:%Y%m%d}.json',['采购计划id'],unique=True,evidence=records.copy()))
            inputs['master_path']=str(acquire(choose(f'hej_master_item/{day:%Y%m}/{day:%d}/')))
            inputs['supply_path']=str(acquire(choose(f'env/prod/goods/全量门店货源_{business.isoformat()}',first=True)))
            inputs['supply_date']=business.isoformat()
            inputs['snapshot_date']=dashboard_date;inputs['rules_path']=self.config['rules_path']
        else:
            objects=self.objects(f'env/prod/primateExcel/{day:%Y%m}/{day:%d}/order/export/file/')+self.objects(f'env/prod/procurementV2Excel/{day:%Y%m}/{day:%d}/order/export/file/')
            eligible_channels = ['1688'] if metric == 'refund' else ['1688', 'PDD']
            merge_keys = ['渠道订单编号'] if metric == 'procurement' else ['渠道订单编号', 'mtSku']
            for role,field in [('payment','orders_path')]+([('local','local_orders_path')] if metric=='procurement' else []):
                old,new=select_orders(objects,dashboard_date,business.isoformat(),role)
                inputs[field]=str(write_merged_manifest(acquire(old),acquire(new),folder/(role+'.json'),merge_keys,evidence=records.copy(),eligible_channels=LOCAL_PURCHASE_CHANNELS if role=='local' else eligible_channels))
            if metric=='procurement':inputs['local_orders_date']=business.isoformat()
            if metric=='timeliness':
                from .timeliness import category_assessment_date, daily_assessment_basis
                category_day=category_assessment_date(inputs['business_date'])
                if category_day and daily_assessment_basis(inputs['business_date']) == 'pickup48h':
                    master,record=self.category_master(category_day,progress)
                    inputs.update(category_master_path=str(master),category_master_date=category_day.isoformat())
                    records.append(record)
        progress('锁定SRM只读关系及业务日历史')
        mapping,history=self.mapping(day,folder);inputs.update(mapping_path=str(mapping),srm_history_path=str(history))
        manifest=folder/'自动来源批次.json'
        manifest.write_text(json.dumps(dict(dashboard_date=dashboard_date,metric=metric,files=records,
            relation_notice='实际取数时点SRM关系候选，合作身份及负责人沿用引擎业务日历史核验；历史不回写',
            inputs=inputs,created_at=datetime.now(timezone.utc).isoformat()),ensure_ascii=False,indent=2),encoding='utf-8')
        inputs['source_manifest_path']=str(manifest)
        return inputs
