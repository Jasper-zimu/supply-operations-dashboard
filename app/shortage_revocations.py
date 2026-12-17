"""按业务日期撤销商责缺品记录，供积分与月罚款共用。"""
from contextlib import closing
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .storage import encode, now


def record_shortage_revocations(store, records):
    prepared = []
    for record in records:
        row = {key: str(record[key]).strip() for key in (
            'id', 'supplier_no', 'supplier_name', 'start', 'end', 'sku', 'category', 'reason')}
        start, end = (date.fromisoformat(row[key]).isoformat() for key in ('start', 'end'))
        if (start != row['start'] or end != row['end'] or start > end
                or any(not row[key] for key in ('id', 'supplier_no', 'supplier_name', 'reason'))
                or row['category'] not in ('', '库存不足') or not (row['sku'] or row['category'])):
            raise ValueError('缺品人工撤销范围无效')
        prepared.append(row)
    with store.connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS shortage_revocations (
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS immutable_shortage_revocations_update
                BEFORE UPDATE ON shortage_revocations BEGIN SELECT RAISE(ABORT,'人工撤销历史不可修改'); END;
            CREATE TRIGGER IF NOT EXISTS immutable_shortage_revocations_delete
                BEFORE DELETE ON shortage_revocations BEGIN SELECT RAISE(ABORT,'人工撤销历史不可删除'); END;
        """)
        conn.execute('BEGIN IMMEDIATE')
        for row in prepared:
            payload = encode(row)
            old = conn.execute('SELECT payload FROM shortage_revocations WHERE id=?', (row['id'],)).fetchone()
            if old is None:
                conn.execute('INSERT INTO shortage_revocations VALUES (?,?,?)', (row['id'], payload, now()))
            elif old['payload'] != payload:
                raise ValueError('人工撤销编号已用于其他记录')


def read_shortage_revocations(data_dir):
    path = Path(data_dir) / 'results.sqlite3'
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shortage_revocations'").fetchone():
            return []
        return [dict(json.loads(payload), created_at=created)
                for payload, created in conn.execute('SELECT payload,created_at FROM shortage_revocations ORDER BY id')]


def in_window(records, start, end):
    return [r for r in records if r['start'] <= end and r['end'] >= start]


def revocation_version(records):
    return sha256(encode(records).encode()).hexdigest() if records else ''


def revoked_shortage(records, row):
    supplier_no = str(row.get('supplier_no') or '').strip()
    sku = str(row.get('牵牛花sku') or '').strip()
    for record in records:
        if record['supplier_no'] != supplier_no or record['sku'] and record['sku'] != sku:
            continue
        if not record['category']:
            return True
        text = str(row.get('计划状态说明') or '').casefold()
        category = str(row.get('货源异常分类') or row.get('二级分类') or '').strip().casefold()
        # 一条明细同时明确报告SKU不存在时，该商责原因仍有效。
        if 'sku信息不存在' in text or category in ('sku不存在', 'sku信息不存在', '货源异常--sku不存在'):
            continue
        if category in ('库存不足', '货源异常--库存不足') or '库存不足' in text or '该商品仅剩' in text:
            return True
    return False
