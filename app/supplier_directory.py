"""SRM当前主体状态和商管负责人；只投影展示，不改写已保存业务归属。"""
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from uuid import uuid4


SCHEMA='srm-current-suppliers-v1'


class SupplierDirectory:
    def __init__(self,payload):
        if payload.get('schema')!=SCHEMA or not isinstance(payload.get('suppliers'),list) or not payload['suppliers']:
            raise ValueError('SRM当前主体名单无效，保留上次成功名单')
        stamp=datetime.fromisoformat(payload['queried_at'])
        if stamp.tzinfo is None:raise ValueError('SRM名单同步时间缺少时区')
        self.queried_at=payload['queried_at'];self.by_no={};self.by_id={};self.names=defaultdict(set)
        for row in payload['suppliers']:
            no=str(row.get('supplier_no') or '').strip()
            if not no or no in self.by_no:raise ValueError('SRM主体编号缺失或重复')
            if not str(row.get('supplier_name') or '').strip():raise ValueError('SRM主体名称缺失')
            if type(row.get('cooperation_status')) is not int or type(row.get('deleted')) is not int:
                raise ValueError('SRM主体状态格式无效')
            count = row.get('active_point_count', 0)
            if type(count) is not int or count < 0:
                raise ValueError('SRM合作店铺数量无效')
            self.by_no[no]=row
            identity=str(row.get('supplier_id') or '')
            if identity:
                if identity in self.by_id:raise ValueError('SRM主体ID重复')
                self.by_id[identity]=no
            if row.get('supplier_name'):self.names[row['supplier_name']].add(no)

    def active(self,row):
        return row['cooperation_status'] == 2 and row['deleted'] == 0 and row.get('active_point_count', 0) > 0

    def resolve(self,row):
        no=str(row.get('supplier_no') or row.get('supplier_code') or '').strip()
        if no:
            current=self.by_no.get(no)
            identity=str(row.get('supplier_id') or '')
            if current is None or identity and str(current.get('supplier_id') or '')!=identity:return None
            return current
        identity=str(row.get('supplier_id') or '')
        if identity:return self.by_no.get(self.by_id.get(identity,''))
        matches=self.names.get(row.get('supplier') or row.get('supplier_name'),set())
        return self.by_no[next(iter(matches))] if len(matches)==1 else None

    def project(self,rows,*,partner_only=False):
        output=[]
        for original in rows:
            if partner_only and original.get('identity')!='partner':
                output.append(deepcopy(original));continue
            current=self.resolve(original)
            if current is None or not self.active(current):continue
            row=deepcopy(original)
            row.update(supplier_no=current['supplier_no'],saved_owner=original.get('saved_owner',original.get('owner')),
                       owner=str(current.get('responsible_person') or '').strip() or '待分配')
            output.append(row)
        return output

    def members(self):
        return sorted([dict(supplier_no=no,supplier_name=row['supplier_name'],owner=str(row.get('responsible_person') or '').strip() or '待分配')
                       for no,row in self.by_no.items() if self.active(row)],key=lambda r:(r['supplier_name'],r['supplier_no']))

    def metadata(self):
        return dict(queried_at=self.queried_at,policy='subject_and_shop_active',active_count=sum(self.active(r) for r in self.by_no.values()),
                    notice='仅展示SRM中仍在合作且拥有合作中店铺的供应商。商管负责人为最新同步值。')


def directory_path(data_dir):return Path(data_dir)/'supplier_score/current_directory.json'


def load_directory(data_dir):
    path=directory_path(data_dir)
    if not path.is_file():return None
    return SupplierDirectory(json.loads(path.read_text(encoding='utf-8-sig')))


def project_score(snapshot,scope):
    if scope is None:return snapshot
    snapshot=deepcopy(snapshot);snapshot['suppliers']=scope.project(snapshot.get('suppliers',[]))
    snapshot['supplier_directory']=scope.metadata()
    for report in snapshot.get('monthly_reports',[]):
        source_rows=report.get('rows',[]);report['rows']=scope.project(source_rows)
        report['source_supplier_count']=len(source_rows)
    return snapshot


def fetch_directory(config,folder):
    from psycopg2 import sql
    from psycopg2.extras import RealDictCursor
    from .remote_sources import srm_credentials,srm_connection
    pg=srm_credentials(config['workbench_root'])
    with srm_connection(pg,folder) as connection,connection.cursor(cursor_factory=RealDictCursor) as cursor:
        schema = sql.Identifier(pg.get('schema', 'srm'))
        cursor.execute(sql.SQL('''
            SELECT s.supplier_id, s.supplier_no, s.supplier_name, s.cooperation_status,
                   s.deleted, s.responsible_person, COALESCE(p.active_point_count, 0) AS active_point_count
            FROM {}.srm_supplier s
            LEFT JOIN (
                SELECT supplier_id, COUNT(*) AS active_point_count
                FROM {}.srm_supply_point
                WHERE status = 2 AND deleted = 0
                GROUP BY supplier_id
            ) p ON p.supplier_id = s.supplier_id
            ORDER BY s.supplier_no
        ''').format(schema, schema))
        rows=[dict(row) for row in cursor.fetchall()]
    return dict(schema=SCHEMA,queried_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),suppliers=rows)


def _atomic(path,value):
    path.parent.mkdir(parents=True,exist_ok=True);temporary=path.with_name(path.name+'.'+uuid4().hex+'.tmp')
    try:
        temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8');temporary.replace(path)
    finally:temporary.unlink(missing_ok=True)


class SupplierDirectorySync:
    def __init__(self,data_dir,config_provider,*,fetcher=None,interval=900):
        self.data_dir=Path(data_dir);self.config_provider=config_provider;self.fetcher=fetcher or fetch_directory
        self.interval=interval;self.stop=threading.Event();self.thread=None;self.lock=threading.Lock()
        self.status_path=self.data_dir/'supplier_score/directory_status.json'

    def status(self):
        try:return json.loads(self.status_path.read_text(encoding='utf-8'))
        except (OSError,ValueError):return dict(last_check=None,last_success=None,error='等待SRM主体名单同步')

    def once(self):
        with self.lock:
            checked=datetime.now(timezone.utc).isoformat(timespec='seconds')
            old=self.status()
            try:
                value=self.fetcher(dict(self.config_provider()),self.data_dir/'supplier_score/directory_connection')
                scope=SupplierDirectory(value)
                members=scope.members()
                _atomic(directory_path(self.data_dir),value)
                _atomic(self.status_path,dict(last_check=checked,last_success=scope.queried_at,error=None,active_count=len(members)))
                return True
            except Exception:
                _atomic(self.status_path,dict(last_check=checked,last_success=old.get('last_success'),error='SRM主体名单同步未完成，继续使用上次成功名单，稍后重试'))
                return False

    def start(self):
        def loop():
            while not self.stop.is_set():
                # 允许程序先启动、稍后写入自动化配置；配置出现后立即进入下一轮同步。
                if (self.data_dir/'automation/settings.json').is_file():self.once()
                if self.stop.wait(self.interval):break
        self.thread=threading.Thread(target=loop,daemon=True,name='SRM主体与商管同步');self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(5)
