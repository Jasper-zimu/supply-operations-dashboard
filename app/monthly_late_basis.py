"""未准时罚款金额依据：全单分摊扣SKU成功退款，净额最低0、超额单列；不替代采购净额。"""
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from .assessment_rules import allocate_paid
from .procurement import decimal,REF
from .monthly_order_source import _validated_database

VERSION='monthly-late-basis-20261111.1'

def _amount(value,label):
    result=decimal(value)
    if result is None or result<0:raise ValueError(label+'缺失、不可解析或为负，须核查')
    return result

def _refund(copies):
    events={}
    for row in copies:
        if not any(row.get(k) for k in REF):continue
        arrays={k:str(row.get(k,'')).replace('\r\n','\n').replace('\r','\n').split('\n') for k in REF}
        if len({len(v) for v in arrays.values()})>1:raise ValueError('退款数组错位，不能核定SKU净实付')
        for i in range(len(arrays[REF[0]])):
            e={k:arrays[k][i].strip() for k in REF}
            if e['退款状态']!='退款成功':continue
            rid=e['退款单号']
            if not rid:raise ValueError('成功退款缺少编号')
            signature=(_amount(e['退款金额/元'],'成功退款金额'),e['退款数量'],e['退款时间'])
            if rid in events and events[rid]!=signature:raise ValueError('同订单SKU退款编号冲突')
            events[rid]=signature
    return sum((x[0] for x in events.values()),Decimal(0))

def calculate_late_basis(partition,late_records):
    database=partition['database'];db=Path(database['path']).resolve();stat=db.stat()
    meta=_validated_database(str(db),stat.st_size,stat.st_mtime_ns,database['sha256'],partition['signature'])
    if meta['date_field']!='支付时间':raise ValueError('未准时金额须使用支付日订单分区')
    late={};suppliers=set();by_order=defaultdict(dict)
    for r in late_records:
        key=(str(r['channel']).strip().upper(),str(r['order_no']).strip(),str(r['sku']).strip());no=r['supplier_no']
        if not no or not all(key):raise ValueError('未准时SKU或供应商依据不完整')
        if key in late and late[key]!=no:raise ValueError('同一未准时订单SKU对应多个供应商主体')
        late[key]=no;suppliers.add(no);by_order[key[:2]][key[2]]=no
    totals=defaultdict(Decimal);bad=set();issues=[];allocations=[];adjustments=[];seen=set()
    def process(order,rows):
        affected=set(by_order[order].values())
        try:
            grouped=defaultdict(list);paid=set()
            for r in rows:
                if r.get('支付状态')=='未支付':raise ValueError('全单含未支付记录，须核查实际分摊范围')
                sku=str(r.get('mtSku','')).strip()
                if not sku:raise ValueError('全单SKU缺失，分摊权重不完整')
                grouped[sku].append(r)
                if str(r.get('整单实付/元','')).strip():paid.add(_amount(r['整单实付/元'],'整单实付'))
            if len(paid)!=1:raise ValueError('整单实付缺失或不同副本金额不一致')
            weights={};refunds={}
            for sku,copies in grouped.items():
                values={(_amount(r.get('订单商品实际补货数'),'SKU补货数'),_amount(r.get('采购成本/元'),'SKU成本')) for r in copies}
                if len(values)!=1:raise ValueError('SKU数量或成本副本冲突')
                qty,cost=next(iter(values));weights[sku]=qty*cost;refunds[sku]=_refund(copies)
                if len({str(r.get('支付时间','')).strip() for r in copies})!=1:raise ValueError('同一订单SKU支付时间不一致')
            if any(sku not in grouped for sku in by_order[order]):raise ValueError('未准时SKU在全单权重中缺失')
            values=allocate_paid(next(iter(paid)),weights,refunds)
            for sku,value in values.items():
                key=(*order,sku);no=late.get(key)
                if no is not None:totals[no]+=value['net'];seen.add(key)
                allocation=dict(channel=order[0],order_no=order[1],sku=sku,supplier_no=no,is_late=no is not None,
                    weight=str(weights[sku]),allocated=str(value['allocated']),successful_refund=str(value['successful_refund']),net=str(value['net']),refund_excess=str(value['refund_excess']),
                    source_rows=[{k:r.get(k) for k in ('_source_sheet','_source_row','_source_file')} for r in grouped[sku]])
                allocations.append(allocation)
                if value['refund_excess']>0:
                    adjustments.append(dict(allocation,adjustment='SKU成功退款超过分摊实付，净额按0，原退款及超额保留'))
        except ValueError as exc:
            bad.update(affected);issues.append(dict(channel=order[0],order_no=order[1],suppliers=sorted(affected),issue=str(exc)))
    if late:
        with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as c:
            c.execute('CREATE TEMP TABLE targets(channel TEXT,order_no TEXT,PRIMARY KEY(channel,order_no))')
            c.executemany('INSERT OR IGNORE INTO targets VALUES (?,?)',sorted({key[:2] for key in late}))
            query='''SELECT r.payload,t.channel,t.order_no FROM order_rows r JOIN targets t
              ON UPPER(TRIM(json_extract(r.payload,'$."采购渠道"')))=t.channel
              AND TRIM(json_extract(r.payload,'$."渠道订单编号"'))=t.order_no ORDER BY t.channel,t.order_no,r.ordinal'''
            order=None;rows=[]
            for payload,channel,order_no in c.execute(query):
                key=channel,order_no
                if order is not None and key!=order:process(order,rows);rows=[]
                order=key;rows.append(json.loads(payload))
            if order is not None:process(order,rows)
    for key,no in late.items():
        if key not in seen and no not in bad:
            bad.add(no);issues.append(dict(channel=key[0],order_no=key[1],suppliers=[no],issue='未找到完整的未准时SKU实付分摊依据'))
    return dict(version=VERSION,complete=not issues,by_supplier={no:dict(amount=None if no in bad else str(totals[no]),amount_candidate=str(totals[no])) for no in sorted(suppliers)},allocations=allocations,adjustments=adjustments,issues=issues,source_partition=database)
