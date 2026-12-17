"""不可变结果版本库。历史查询只读已保存的归属，不查询今日名单。"""
from contextlib import contextmanager
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
import json
import sqlite3
from uuid import uuid4


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class ResultStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            # 内网快照有长只读事务；WAL让读快照不阻塞计算提交。
            if conn.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'wal':
                conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS mappings (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS p0_versions (
                    id TEXT PRIMARY KEY, month TEXT NOT NULL, skus TEXT NOT NULL,
                    source_hash TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS results (
                    id TEXT PRIMARY KEY, metric TEXT NOT NULL, business_date TEXT NOT NULL,
                    revision INTEGER NOT NULL, data TEXT NOT NULL,
                    mapping_version TEXT NOT NULL REFERENCES mappings(id),
                    rule_version TEXT NOT NULL, inputs TEXT NOT NULL,
                    p0_version TEXT REFERENCES p0_versions(id),
                    corrects TEXT REFERENCES results(id), created_at TEXT NOT NULL,
                    UNIQUE(metric, business_date, revision)
                );
            ''')
            for table in ('mappings', 'p0_versions', 'results'):
                for operation in ('UPDATE', 'DELETE'):
                    conn.execute(f'''CREATE TRIGGER IF NOT EXISTS immutable_{table}_{operation}
                        BEFORE {operation} ON {table}
                        BEGIN SELECT RAISE(ABORT, '历史版本不可修改，请另建版本'); END''')

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def save_mapping(self, snapshot):
        payload = encode(snapshot)
        identity = sha256(payload.encode('utf-8')).hexdigest()
        with self.connect() as conn:
            conn.execute('INSERT OR IGNORE INTO mappings VALUES (?,?,?)', (identity, payload, now()))
        return identity

    def save_p0(self, month, skus, source_hash):
        if not isinstance(month, str) or len(month) != 7:
            raise ValueError('月份应为YYYY-MM')
        date.fromisoformat(month + '-01')
        codes = []
        for sku in skus:
            if not isinstance(sku, str) or not sku.strip() or not sku.strip().isascii() or not sku.strip().isdecimal():
                raise ValueError('SKU必须是数字文本，不能含科学计数法或小数')
            codes.append(sku.strip())
        codes = list(dict.fromkeys(codes))
        if not codes or not source_hash:
            raise ValueError('P0名单及来源摘要不能为空')
        identity = uuid4().hex
        with self.connect() as conn:
            conn.execute('INSERT INTO p0_versions VALUES (?,?,?,?,?)', (identity, month, encode(codes), source_hash, now()))
        return identity

    def get_p0(self, version):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM p0_versions WHERE id=?', (version,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result['skus'] = json.loads(result['skus'])
        return result

    def save_result(self, metric, business_date, data, mapping_version, rule_version, inputs,
                    *, p0_version=None, correction=False):
        date.fromisoformat(business_date)
        if not metric or not rule_version:
            raise ValueError('指标及规则版本不能为空')
        payload, input_json = encode(data), encode(inputs)
        identity = uuid4().hex
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            previous = conn.execute('''SELECT id,revision FROM results
                WHERE metric=? AND business_date=? ORDER BY revision DESC LIMIT 1''',
                (metric, business_date)).fetchone()
            if previous and not correction:
                raise ValueError('该日期已有结果，请明确另存更正版本')
            if correction and previous is None:
                raise ValueError('没有原结果，不能创建更正版本')
            revision = previous['revision'] + 1 if previous else 1
            conn.execute('INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?)', (
                identity, metric, business_date, revision, payload, mapping_version,
                rule_version, input_json, p0_version, previous['id'] if previous else None, now()))
        return identity

    def get_result(self, metric, business_date, version=None):
        # 默认保留原发布版本，显式批准的1688切换区间优先读取新口径。
        with self.connect() as conn:
            sql = '''SELECT r.*,m.payload AS mapping_payload FROM results r
                JOIN mappings m ON m.id=r.mapping_version
                WHERE r.metric=? AND r.business_date=?'''
            params = [metric, business_date]
            if version is not None:
                sql += ' AND r.id=?'
                params.append(version)
            order = 'r.revision ASC'
            if metric == 'timeliness' and version is None:
                from .timeliness import DAILY_ORDER_RULE_PARAMS, daily_order_rule_sql
                order = f'CASE WHEN {daily_order_rule_sql("r.")} THEN 1 ELSE 0 END DESC, r.revision ASC'
                params.extend(DAILY_ORDER_RULE_PARAMS)
            if metric == 'refund' and version is None:
                from .refund import REFUND_CUTOVER_PAYMENT, REFUND_ENGINE_VERSION
                if business_date >= REFUND_CUTOVER_PAYMENT:
                    order = ("CASE WHEN r.rule_version=? AND json_extract(r.data,'$.provenance.observation_date')="
                             "date(r.business_date,'+30 days') THEN 1 ELSE 0 END DESC, r.revision ASC")
                    params.append(REFUND_ENGINE_VERSION)
            row = conn.execute(sql + ' ORDER BY ' + order + ' LIMIT 1', params).fetchone()
        if row is None:
            return None
        result = dict(row)
        result['data'] = json.loads(result['data'])
        if metric == 'timeliness' and version is None:
            from .timeliness import select_daily_timeliness
            result['data'] = select_daily_timeliness(result['data'], self.path.parent, result['id'])
        from .p0_supplements import apply_supplement
        result['data'] = apply_supplement(result['data'], self.path.parent, result['id'])
        if result['data'].get('provenance',{}).get('p0_supplement_of')==result['id']:
            result['p0_version']=result['data']['provenance']['p0_version']
        if result['data'].get('provenance',{}).get('pickup_supplement_of')==result['id']:
            result['p0_version']=result['data']['provenance'].get('p0_version')
        result['inputs'] = json.loads(result['inputs'])
        result['mapping'] = json.loads(result.pop('mapping_payload'))
        return result

    def list_p0(self):
        with self.connect() as conn:
            rows = conn.execute('SELECT id,month,skus,source_hash,created_at FROM p0_versions ORDER BY created_at DESC,rowid DESC').fetchall()
        return [{**{k:r[k] for k in ('id','month','source_hash','created_at')}, 'count':len(json.loads(r['skus']))} for r in rows]

    def list_results(self):
        with self.connect() as conn:
            rows = conn.execute('SELECT id,metric,business_date,revision,mapping_version,rule_version,p0_version,corrects,created_at FROM results ORDER BY business_date DESC,revision ASC').fetchall()
        return [dict(row) for row in rows]

    def list_result_references(self):
        with self.connect() as conn:
            rows = conn.execute('''SELECT id,metric,business_date,revision FROM results
                ORDER BY business_date DESC,revision ASC''').fetchall()
        return [dict(row) for row in rows]

    def dashboard_result_versions(self, windows):
        versions = {}
        with self.connect() as conn:
            for metric, (start, end) in windows.items():
                rows = conn.execute('''SELECT id,business_date FROM results
                    WHERE metric=? AND business_date BETWEEN ? AND ?
                    ORDER BY business_date DESC,revision DESC''', (metric, start, end))
                for row in rows:
                    versions.setdefault((metric, row['business_date']), []).append(row['id'])
        return versions
