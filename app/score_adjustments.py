"""特殊积分和罚款事实，仅记录核定变动，不执行财务收缴。"""
from datetime import date
import re
from uuid import uuid4

from .automation import shanghai_clock
from .storage import encode, now


START_DATE = date(2026, 11, 19)
FIELDS = {'supplier_no', 'kind', 'sign', 'amount', 'reason', 'request_id'}


def _text(value, label, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f'{label}须为1至{maximum}字符的有效文本')
    return value.strip()


def _request_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9-]{16,64}', value):
        raise ValueError('请求编号须为16至64位ASCII字母、数字或连字符')
    return value


def _amount(value):
    # 只接收普通十进制文本，不接收公式、科学计数法或浮点数。
    # 长度约束保护输入边界，不设置业务金额上限；文本处理避免大数舍入。
    if (not isinstance(value, str) or len(value) > 128 or
            not re.fullmatch(r'[0-9]+(?:\.[0-9]{1,2})?', value)):
        raise ValueError('数额须为正数十进制文本，最多两位小数且最多128字符')
    integer, _, fraction = value.partition('.')
    normalized = (integer.lstrip('0') or '0') + '.' + fraction.ljust(2, '0')
    if normalized == '0.00':
        raise ValueError('数额必须大于0')
    return normalized


def _opposite(value):
    if value == '0.00':
        return value
    return value[1:] if value.startswith('-') else '-' + value


class ScoreAdjustments:
    """供应商快照由调用方在服务器验证，本模块锁定其名称和负责人。"""

    def __init__(self, store, today=None):
        self.store = store
        if today is None:
            self.clock = lambda: shanghai_clock().date()
        elif callable(today):
            self.clock = today
        else:
            fixed = date.fromisoformat(today) if isinstance(today, str) else today
            if type(fixed) is not date:
                raise ValueError('测试日期须为YYYY-MM-DD或date')
            self.clock = lambda: fixed
        with self.store.connect() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS special_score_events (
                    id TEXT PRIMARY KEY,
                    request_id TEXT UNIQUE NOT NULL,
                    supplier_no TEXT NOT NULL,
                    supplier_name TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    assessment_date TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('points','fine')),
                    sign TEXT NOT NULL CHECK(sign IN ('+','-')),
                    amount TEXT NOT NULL,
                    points_delta TEXT NOT NULL,
                    fine_amount TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('record','void')),
                    target_id TEXT REFERENCES special_score_events(id),
                    created_at TEXT NOT NULL,
                    request_payload TEXT NOT NULL,
                    CHECK((action='record' AND target_id IS NULL) OR
                          (action='void' AND target_id IS NOT NULL))
                );
                CREATE UNIQUE INDEX IF NOT EXISTS special_score_one_void
                    ON special_score_events(target_id) WHERE action='void';
                CREATE TRIGGER IF NOT EXISTS immutable_special_score_events_UPDATE
                    BEFORE UPDATE ON special_score_events
                    BEGIN SELECT RAISE(ABORT,'特殊积分与罚款历史不可修改'); END;
                CREATE TRIGGER IF NOT EXISTS immutable_special_score_events_DELETE
                    BEFORE DELETE ON special_score_events
                    BEGIN SELECT RAISE(ABORT,'特殊积分与罚款历史不可删除'); END;
            ''')

    def _day(self):
        current = self.clock()
        if type(current) is not date:
            raise ValueError('服务器考核日期无效')
        if current < START_DATE:
            raise ValueError('特殊积分与罚款从2026-11-19考核日起启用')
        return current.isoformat()

    @staticmethod
    def _public(row):
        return {key: row[key] for key in row.keys() if key != 'request_payload'}

    def events(self):
        """按追加顺序返回独立副本，包含原始录入和全部撤销冲销历史。"""
        with self.store.connect() as conn:
            return [self._public(row) for row in conn.execute(
                'SELECT * FROM special_score_events ORDER BY rowid').fetchall()]

    def _replay(self, conn, request_id, payload):
        previous = conn.execute('SELECT * FROM special_score_events WHERE request_id=?',
                                (request_id,)).fetchone()
        if previous is None:
            return None
        if previous['request_payload'] != payload:
            raise ValueError('请求编号冲突：同一编号已用于不同内容')
        return self._public(previous)

    @staticmethod
    def _insert(conn, event, payload):
        values = dict(event, request_payload=payload)
        columns = ','.join(values)
        placeholders = ','.join('?' for _ in values)
        conn.execute(f'INSERT INTO special_score_events ({columns}) VALUES ({placeholders})',
                     tuple(values.values()))
        return event

    def record(self, body, supplier):
        if not isinstance(body, dict) or set(body) != FIELDS:
            raise ValueError('录入字段须恰为供应商编号、类型、正负、数额、理由和请求编号')
        number = _text(body['supplier_no'], '供应商编号', 200)
        kind, sign = body['kind'], body['sign']
        if kind not in ('points', 'fine') or sign not in ('+', '-'):
            raise ValueError('类型须为积分或罚款，正负须为+或-')
        if kind == 'fine' and sign != '+':
            raise ValueError('罚款只允许正额，撤销请使用撤销入口')
        amount = _amount(body['amount'])
        reason = _text(body['reason'], '理由', 500)
        request_id = _request_id(body['request_id'])
        if not isinstance(supplier, dict):
            raise ValueError('缺少服务器验证的供应商快照')
        if supplier.get('supplier_no') != number:
            raise ValueError('供应商编号与服务器快照不匹配')
        name = _text(supplier.get('supplier_name'), '供应商名称', 500)
        owner = supplier.get('owner', '')
        if not isinstance(owner, str) or len(owner) > 500:
            raise ValueError('供应商负责人须为最多500字符的文本')
        payload = encode(dict(action='record', supplier_no=number, kind=kind, sign=sign,
                              amount=amount, reason=reason))
        with self.store.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            previous = self._replay(conn, request_id, payload)
            if previous is not None:
                return previous
            assessment_date = self._day()
            delta = amount if sign == '+' else '-' + amount
            event = dict(id=uuid4().hex, request_id=request_id, supplier_no=number,
                         supplier_name=name, owner=owner.strip(), assessment_date=assessment_date,
                         kind=kind, sign=sign, amount=amount,
                         points_delta=delta if kind == 'points' else '0.00',
                         fine_amount=amount if kind == 'fine' else '0.00',
                         reason=reason, action='record', target_id=None, created_at=now())
            return self._insert(conn, event, payload)

    def void(self, identity, reason, request_id):
        """追加撤销冲销事件；消费者按有效原始记录重放余额，避免封顶误差。"""
        identity = _text(identity, '原记录编号', 128)
        reason = _text(reason, '撤销理由', 500)
        request_id = _request_id(request_id)
        payload = encode(dict(action='void', target_id=identity, reason=reason))
        with self.store.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            previous = self._replay(conn, request_id, payload)
            if previous is not None:
                return previous
            original = conn.execute('SELECT * FROM special_score_events WHERE id=?',
                                    (identity,)).fetchone()
            if original is None or original['action'] != 'record':
                raise ValueError('只能撤销已存在的原始录入记录')
            if conn.execute('SELECT 1 FROM special_score_events WHERE target_id=?',
                            (identity,)).fetchone():
                raise ValueError('该记录已撤销，不能重复撤销')
            event = self._public(original)
            event.update(id=uuid4().hex, request_id=request_id, action='void', target_id=identity,
                         reason=reason, assessment_date=self._day(), created_at=now(),
                         sign='-' if original['sign'] == '+' else '+',
                         points_delta=_opposite(original['points_delta']),
                         fine_amount=_opposite(original['fine_amount']))
            return self._insert(conn, event, payload)
