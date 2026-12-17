"""可审计的订单实付分摊；调用者必须提供目标订单的完整 SKU 原始行。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Iterable, Mapping

PAYMENT_COLUMNS = ('整单实付/元', '实付金额', '实付金额/元', '订单实付金额', '订单实付金额/元')
REFUND_COLUMNS = ('退款金额/元', '退款金额')
KEY_COLUMNS = ('采购渠道', '渠道订单编号', 'mtSku')


@dataclass(frozen=True)
class LatePaidBasis:
    net_paid: str | None
    status: str
    reason: str


def _text(value: object) -> str:
    text = '' if value is None else str(value).strip()
    return '' if text.lower() in ('nan', 'none', '<na>') else text


def _value(row: Mapping, column: str) -> str:
    target = column.lower().replace(' ', '')
    return next((_text(v) for k, v in row.items() if str(k).lower().replace(' ', '') == target), '')


def late_key(row: Mapping) -> tuple[str, str, str]:
    return tuple(_value(row, c) for c in KEY_COLUMNS)


def _number(value: object, label: str) -> Decimal:
    try:
        amount = Decimal(_text(value).replace(',', ''))
    except InvalidOperation:
        raise ValueError(f'{label}缺失或不是有效金额/数量') from None
    if not amount.is_finite() or amount < 0:
        raise ValueError(f'{label}不是非负有限数值')
    return amount


def _cents(value: object, label: str) -> int:
    amount = _number(value, label) * 100
    if amount != amount.to_integral_value():
        raise ValueError(f'{label}精度超过分')
    return int(amount)


def _money(cents: int) -> str:
    return f'{cents // 100}.{cents % 100:02d}'


def _aliases(row: Mapping, columns: tuple[str, ...], label: str) -> str:
    values = [_value(row, c) for c in columns if _value(row, c)]
    if not values:
        raise ValueError(f'缺少{label}')
    numbers = {_cents(v, label) for v in values}
    if len(numbers) != 1:
        raise ValueError(f'{label}字段冲突')
    return values[0]


def _calculate_order(rows: list[Mapping], targets: set[tuple]) -> dict[tuple, LatePaidBasis]:
    payments = set()
    weights = {}
    refunds = {}
    sku_fields = {}
    for row in rows:
        key = late_key(row)
        if not key[2]:
            raise ValueError('整单存在空SKU，无法证明全单分摊权重')
        payments.add(_cents(_aliases(row, PAYMENT_COLUMNS, '整单实付金额'), '整单实付金额'))
        quantity = _number(_value(row, '订单商品实际补货数'), '订单商品实际补货数')
        cost = _number(_value(row, '采购成本/元'), '采购成本/元')
        weight = Fraction(quantity) * Fraction(cost)
        if key in sku_fields and sku_fields[key] != (quantity, cost):
            raise ValueError("相同订单SKU副本数量或采购成本冲突")
        sku_fields[key] = (quantity, cost)
        if key in weights and weights[key] != weight:
            raise ValueError('相同订单SKU副本商品金额冲突')
        weights[key] = weight
        raw = [_value(row, '退款单号'), _value(row, '退款状态')]
        refund_amounts = [_value(row, c) for c in REFUND_COLUMNS if _value(row, c)]
        if len(set(refund_amounts)) > 1:
            raise ValueError('退款金额字段冲突')
        raw.append(refund_amounts[0] if refund_amounts else '')
        if not any(raw):
            continue
        arrays = [text.replace('\r\n', '\n').replace('\r', '\n').split('\n') for text in raw]
        if len({len(a) for a in arrays}) != 1:
            raise ValueError('退款数组错位')
        for refund_id, status, amount in zip(*arrays):
            refund_id, status, amount = (v.strip() for v in (refund_id, status, amount))
            if not refund_id:
                if '退款成功' in status or amount:
                    raise ValueError('退款记录缺少退款单号')
                continue
            parsed = _cents(amount, '退款金额') if amount else None
            if '退款成功' in status and parsed is None:
                raise ValueError('成功退款缺少退款金额')
            record = (key, status, parsed)
            if refund_id in refunds and refunds[refund_id] != record:
                raise ValueError('同退款单号记录冲突')
            refunds[refund_id] = record
    if len(payments) != 1:
        raise ValueError('整单实付金额副本冲突')
    if not targets.issubset(weights):
        raise ValueError('原订单源缺少目标异常SKU')
    total_weight = sum(weights.values(), Fraction())
    if total_weight <= 0:
        raise ValueError('整单商品金额权重合计为零')
    paid = payments.pop()
    exact = {key: paid * weight / total_weight for key, weight in weights.items()}
    allocated = {key: value.numerator // value.denominator for key, value in exact.items()}
    # 最大余数相同时按业务主键排序，保证输入顺序与副本均不影响分摊结果。
    ranked = sorted(exact, key=lambda key: (-(exact[key] - allocated[key]), key))
    for key in ranked[:paid - sum(allocated.values())]:
        allocated[key] += 1
    refunded = {key: 0 for key in weights}
    for key, status, amount in refunds.values():
        if '退款成功' in status:
            refunded[key] += amount
    result = {}
    for key in targets:
        gross, refund = allocated[key], refunded[key]
        reason = (f'整单实付{_money(paid)}元；全单SKU商品金额权重分摊（最大余数法闭合到分）'
                  f'{_money(gross)}元；成功退款按退款单号去重扣减{_money(refund)}元')
        excess = refund > gross
        if excess:
            reason += '；成功退款超过SKU分摊实付，净额按0计，待核查'
        result[key] = LatePaidBasis(_money(max(0, gross - refund)), '待核查' if excess else '完整', reason)
    return result


def unknown_late_paid(late_keys: Iterable[tuple], reason: str) -> dict[tuple, LatePaidBasis]:
    return {tuple(key): LatePaidBasis(None, '待核查', reason) for key in late_keys}


def calculate_late_paid(rows: Iterable[Mapping], late_keys: Iterable[tuple]) -> dict[tuple, LatePaidBasis]:
    """按完整原订单行计算目标异常SKU金额，完整性由原文件读取方保证。"""
    targets = {tuple(_text(v) for v in key) for key in late_keys}
    orders = {}
    for key in targets:
        orders.setdefault(key[:2], [])
    for row in rows:
        order = late_key(row)[:2]
        if order in orders:
            orders[order].append(row)
    result = {}
    for order, order_rows in orders.items():
        subset = {key for key in targets if key[:2] == order}
        try:
            if not order_rows:
                raise ValueError('原订单源未找到目标异常订单')
            result.update(_calculate_order(order_rows, subset))
        except ValueError as exc:
            result.update(unknown_late_paid(subset, str(exc)))
    return result
