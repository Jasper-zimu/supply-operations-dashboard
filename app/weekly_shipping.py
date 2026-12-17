
"""按原参评订单核对最新双源中的发货证据。"""
from datetime import date, timedelta
from pathlib import Path
import re

from lxml import etree

from .timeliness import parse_time, shipping_assessment_status
from .xlsx_reader import NS, WorkbookRows

ORDER_FIELDS = ('渠道订单编号', 'mtSku', '采购渠道', '支付时间', '发货时间')
ORDER_FILE = re.compile(r'^(新)?支付时间订单详情(\d{8})-(\d{8})\.xlsx$')
ROW_END = b'</row>'
XML_ROOT = b'<root xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'


def choose_order_pair(objects, first, last):
    pairs = {}
    for obj in objects:
        match = ORDER_FILE.fullmatch(Path(obj['key']).name)
        if match is None:
            continue
        role = 'new' if '/procurementV2Excel/' in obj['key'] else 'old' if '/primateExcel/' in obj['key'] else None
        if role is None or bool(match[1]) != (role == 'new'):
            continue
        a, b = date.fromisoformat(match[2]), date.fromisoformat(match[3])
        if a <= first <= last <= b:
            group = pairs.setdefault((a, b), {})
            previous = group.get(role)
            if previous is None or (obj['last_modified'], obj['key']) > (previous['last_modified'], previous['key']):
                group[role] = obj
    valid = [(b-a, a, b, pair) for (a,b),pair in pairs.items() if set(pair) == {'old','new'}]
    if not valid:
        raise FileNotFoundError('最新观察日缺少覆盖支付日期区间的新旧订单文件')
    pair = min(valid, key=lambda item: item[:3])[3]
    return pair['old'], pair['new']


def _column(cell):
    return cell.get('r', '').rstrip('0123456789')


def _target_rows(path, orders, progress):
    """对标准订单导出只反序列化匹配订单的行，对其他布局走原读取器。"""
    encoded = {order.encode() for order in orders}
    with WorkbookRows(path) as book:
        found = False
        for name, filename in book.sheets:
            with book.zip.open(filename) as stream:
                first = stream.read(1024 * 1024)
                start = first.find(b'<row ')
                end = first.find(ROW_END, start)
                if start < 0 or end < 0:
                    for row in book.rows(required=ORDER_FIELDS,sheets=[name]):
                        found = True
                        if row[ORDER_FIELDS[0]] in orders:
                            yield row
                    continue
                end += len(ROW_END)
                header = etree.fromstring(XML_ROOT + first[start:end] + b'</root>')[0]
                columns = {_column(cell): book.cell(cell) for cell in header}
                if not set(ORDER_FIELDS) <= set(columns.values()):
                    raise ValueError('订单工作表缺少支付、发货或订单标识字段')
                found = True
                order_column = next(col for col, label in columns.items() if label == ORDER_FIELDS[0])
                needle = rb'<c r="' + order_column.encode() + rb'\d+"[^>]*>'
                # 标准导出的订单号列可以直接比较字节。特殊单元格用原解析器。
                pattern = re.compile(needle + rb'(?:<is><t(?: [^>]*)?>([^<&]*)</t></is>|<v>([^<]*)</v>)?</c>')
                fallback = re.compile(needle)
                data = first[end:]
                progress(f'核对订单：{Path(path).name} / {name}')
                while data:
                    split = data.rfind(ROW_END) + len(ROW_END)
                    if split == len(ROW_END)-1:
                        extra = stream.read(8 * 1024 * 1024)
                        if not extra:
                            break
                        data += extra
                        continue
                    for marker in fallback.finditer(data, 0, split):
                        hit = pattern.match(data,marker.start(),split)
                        value = (hit[1] or hit[2] or b'').strip() if hit else b''
                        kind = marker[0]
                        shared = b't="s"' in kind
                        if hit and hit[2] is not None and not shared and value and b't="str"' not in kind:
                            if value in encoded and len(value) >= 15:
                                raise ValueError('订单编号被存为长数值，无法保留精度')
                        if hit and not shared and value not in encoded:
                            continue
                        if hit and shared and (not value or book.string(int(value)).strip() not in orders):
                            continue
                        row_start = data.rfind(b'<row ',0,marker.start())
                        row_end = data.find(ROW_END,marker.end())+len(ROW_END)
                        if row_start < 0 or row_end < len(ROW_END):
                            raise ValueError('订单工作表行格式无效')
                        row = etree.fromstring(XML_ROOT + data[row_start:row_end] + b'</root>')[0]
                        fields = {columns[col]:book.cell(cell) for cell in row
                                  if (col:=_column(cell)) in columns and columns[col] in ORDER_FIELDS}
                        if fields.get(ORDER_FIELDS[0]) in orders:
                            yield fields
                    data = data[split:] + stream.read(8 * 1024 * 1024)
        if not found:
            raise ValueError('订单工作簿没有可核对的明细工作表')


def latest_shipping_events(old, new, targets, observation, progress=lambda message:None):
    orders = {key[1] for key in targets}
    expected = {key:parse_time(value) for key,value in targets.items()}
    max_date = observation + timedelta(days=1)
    winning = {}
    for path in (new,old):
        source = {}
        for row in _target_rows(path,orders,progress):
            order,sku,channel,pay,ship = (str(row.get(field,'')).strip() for field in ORDER_FIELDS)
            key = (channel.upper(),order,sku)
            if key not in expected or key in winning:
                continue
            if key not in source:
                source[key] = None
            payment, event = parse_time(pay),parse_time(ship)
            if payment != expected[key] or payment is None or event is None or not payment <= event or event.date() >= max_date:
                continue
            if source[key] is None or event < source[key]:
                source[key] = event
        winning.update(source)
    return {key:stamp.isoformat(sep=' ') for key,stamp in winning.items() if stamp is not None}


def scan_targets(data_dir, first, last):
    """锁定原积分批次，并提取整周需要复核的订单SKU键。"""
    import json
    import sqlite3
    from contextlib import closing

    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    from .score_facts import METRIC_RULE_VERSIONS, _readonly

    root = Path(data_dir)
    with closing(_readonly(root/'supplier_score/facts.read.sqlite3')) as conn:
        batches = [dict(row) for row in conn.execute(
            "SELECT * FROM batches WHERE metric='late' AND rule_version=? AND assessment_date BETWEEN ? AND ? ORDER BY assessment_date",
            (METRIC_RULE_VERSIONS['late'], first, last))]
    expected = (date.fromisoformat(last)-date.fromisoformat(first)).days+1
    if len(batches) != expected:
        raise FileNotFoundError('原发货积分批次尚未出齐')
    targets = {}
    with closing(sqlite3.connect((root/'results.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        for batch in batches:
            row = conn.execute("SELECT data FROM results WHERE id=? AND business_date=? AND metric='timeliness'",
                               (batch['result_id'],batch['business_date'])).fetchone()
            if row is None:
                raise ValueError('原发货结果无法读取')
            detail = json.loads(row[0])
            evidence = next((proof for proof in json.loads(batch['proofs']) if proof['role']=='timeliness_orders'),None)
            if evidence is None:
                raise ValueError('原发货明细缺少批次留证')
            from .pickup_history import _verify
            path = detail['details']['timeliness_orders']
            _verify(dict(evidence,path=path))
            batch['detail_path'] = path
            for chunk in pq.ParquetFile(path).iter_batches(columns=[*ORDER_FIELDS,'备注状态','identity']):
                mask = pc.and_(pc.not_equal(chunk.column('备注状态'),'准时发货'),pc.equal(chunk.column('identity'),'partner'))
                for item in chunk.filter(mask).to_pylist():
                    key = detail_key(item)
                    payment = _payment(item)
                    if key in targets and targets[key] != payment:
                        raise ValueError('同一订单SKU存在不同支付时点')
                    targets[key] = payment
    return targets,batches


def detail_key(row):
    return (str(row.get('采购渠道') or '').strip().upper(),
            str(row.get('渠道订单编号') or '').strip(),str(row.get('mtSku') or '').strip())


def _payment(row):
    return parse_time(row['支付时间']).isoformat(sep=' ')



REFRESH_SCHEMA = 1
REFRESH_RULE_VERSION = 2


def refresh_root(data_dir):
    return Path(data_dir)/'supplier_score'/'weekly_shipping'


def read_refresh(data_dir):
    import json
    from hashlib import sha256
    from .storage import encode

    path = refresh_root(data_dir)/'current.json'
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return dict(weeks={},days={},version='')
    if state['schema'] != REFRESH_SCHEMA:
        raise ValueError('周发货回刷版本无法识别')
    expected = sha256(encode([state['weeks'],state['days']]).encode()).hexdigest()
    if expected != state['version']:
        raise ValueError('周发货回刷发布清单校验失败')
    return state


def public_refresh(state):
    return dict(version=state['version'],weeks={key:dict(end=row['end'],version=row['version'],
                source_date=row['source_date'],corrected_rows=row['corrected_rows'],
                updated_late_rows=row.get('updated_late_rows',0))
                for key,row in state['weeks'].items()})


def report_week_ready(published, active, first, last, *, pending=None):
    week = active.get('weeks', {}).get(first, {})
    if (pending and pending.get('start') == first and pending.get('end') == last
            and pending.get('status') in ('正在回刷','待完成')
            and pending.get('source_date','') > week.get('source_date','')):
        return False
    shown = published.get('weeks', {}).get(first, {})
    return bool(active.get('version') and active['version'] == published.get('version')
                and week.get('version') and shown.get('version') == week['version'] and week.get('end') == last)


def effective_batch(batch, state):
    supplement = state['days'].get(batch['assessment_date']) if batch['metric']=='late' else None
    if supplement is None:
        return batch
    if supplement['base_result_id'] != batch['result_id'] or supplement['base_fingerprint'] != batch['fingerprint']:
        raise ValueError('周发货回刷与已保存积分批次版本不一致')
    return dict(batch, **supplement['effective'])


def correct_row(row, events):
    if row['identity'] != 'partner' or row['备注状态'] == '准时发货':
        return row
    payment = parse_time(row['支付时间'])
    stamp = parse_time(events.get(detail_key(row)))
    if payment is None or stamp is None or stamp < payment:
        return row
    status = shipping_assessment_status(payment,stamp)
    text = stamp.isoformat(sep=' ')
    if (row['备注状态'],row.get('发货时间'),row.get('发货判定时间')) == (status,text,text):
        return row
    return dict(row,备注状态=status,发货时间=text,发货判定时间=text)


def _correct_batch(root, batch, events, version):
    import json
    from hashlib import sha256
    from tempfile import NamedTemporaryFile
    import pyarrow as pa
    import pyarrow.parquet as pq
    from .score_facts import extract_result
    from .storage import encode
    from .timeliness import SHIPPING_DAILY_BASIS, SHIPPING_DAILY_ENGINE_VERSION

    day = batch['assessment_date']
    source = pq.ParquetFile(batch['detail_path'])
    folder = root/version
    folder.mkdir(parents=True,exist_ok=True)
    output = folder/(day+'.parquet')
    changes = []
    with NamedTemporaryFile(dir=folder,suffix='.parquet',delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with pq.ParquetWriter(temporary,source.schema_arrow,compression='snappy') as writer:
            for chunk in source.iter_batches(batch_size=32768):
                matched = []
                for i,row in enumerate(chunk.to_pylist()):
                    revised = correct_row(row,events)
                    if revised is row:
                        continue
                    matched.append((i,revised))
                    changes.append(dict(supplier_no=row['supplier_no'], assessment_date=day,
                                        business_date=batch['business_date'], channel=detail_key(row)[0],
                                        order=detail_key(row)[1], sku=detail_key(row)[2], payment=row['支付时间'],
                                        old_status=row['备注状态'], old_shipping=row['发货时间'],
                                        new_status=revised['备注状态'], new_shipping=revised['发货时间']))
                if not matched:
                    writer.write_batch(chunk)
                    continue
                cols = [chunk.column(i) for i in range(len(chunk.schema))]
                for field in ('备注状态','发货时间','发货判定时间'):
                    idx = chunk.schema.get_field_index(field)
                    values = cols[idx].to_pylist()
                    for i,revised in matched:
                        values[i] = revised[field]
                    cols[idx] = pa.array(values,type=chunk.schema.field(idx).type)
                writer.write_batch(pa.RecordBatch.from_arrays(cols,schema=chunk.schema))
        if not changes:
            return {},[]
        # 生成的事实与原结果共用业务日期和编号，回刷版本额外标识。
        if not output.exists():
            temporary.replace(output)
        original = dict(id=batch['result_id'], business_date=batch['business_date'],data={
            'business_date':batch['business_date'], 'details':{'timeliness_orders':str(output)},
            'provenance':dict(timeliness_basis=SHIPPING_DAILY_BASIS,engine_version=SHIPPING_DAILY_ENGINE_VERSION)})
        rows,audit,proofs = extract_result(original,'late')
        old_facts = {row['supplier_no']:row for row in json.loads(batch['rows_json'])}
        from collections import Counter
        corrected = Counter(row['supplier_no'] for row in changes if row['new_status']=='准时发货')
        if len(rows) != len(old_facts) or any(
            row['denominator'] != old_facts[row['supplier_no']]['denominator'] or
            row['numerator'] != old_facts[row['supplier_no']]['numerator']+corrected[row['supplier_no']]
            for row in rows):
            raise ValueError('周发货回刷与原参评口径核对未通过')
        effective=dict(rows_json=encode(rows), audit=encode(audit), proofs=encode(proofs),
                       fingerprint=sha256(encode([version,batch['fingerprint'],proofs[0]['sha256']]).encode()).hexdigest(),
                       refreshed_detail=str(output))
        return dict(base_result_id=batch['result_id'],base_fingerprint=batch['fingerprint'],effective=effective),changes
    finally:
        temporary.unlink(missing_ok=True)


def source_snapshot(data_dir, config, observation, first, last, progress):
    from .remote_sources import RemoteSources

    remote = RemoteSources(config,Path(data_dir)/'automation'/'sources')
    remote.connect()
    objects = [obj for system in ('primateExcel','procurementV2Excel')
               for obj in remote.objects(f'env/prod/{system}/{observation:%Y%m}/{observation:%d}/order/export/file/')]
    objects = choose_order_pair(objects,first,last)
    return [remote.acquire(obj,progress) for obj in objects]


def run_refresh(data_dir, config, first_monday, last_sunday, observation, progress=lambda message:None, *, prepared=None):
    import json
    from hashlib import sha256

    from .lan_publication import atomic_json
    from .monthly_shortage import _take_lock, _release_lock
    from .scoring_policy import START
    from .storage import encode

    if first_monday.weekday()!=0 or last_sunday.weekday()!=6 or last_sunday>=observation or last_sunday<max(START,first_monday):
        raise ValueError('回刷需要已结束、在正式积分范围内的自然周')
    data_dir = Path(data_dir)
    root = refresh_root(data_dir)
    root.mkdir(parents=True,exist_ok=True)
    lock = _take_lock(root/'current.json')
    try:
        first = max(START,first_monday)
        targets,batches = scan_targets(data_dir,first.isoformat(),last_sunday.isoformat())
        old = read_refresh(data_dir)
        if prepared is None:
            sources = source_snapshot(data_dir,config,observation,
                                      first-timedelta(days=3),last_sunday-timedelta(days=3),progress)
            proof = [item for _,item in sources]
        else:
            if prepared['observation'] != observation.isoformat():
                raise ValueError('预取订单观察日期不一致')
            proof = prepared['sources']
            from .inputs import fingerprint
            for item in proof:
                if fingerprint(item['path'],'oss')['sha256'] != item['sha256']:
                    raise ValueError('预取订单来源指纹变化')
            choose_order_pair(proof,first-timedelta(days=3),last_sunday-timedelta(days=3))
        source_version = [(item['key'],item['etag'],item['sha256']) for item in proof]
        version = sha256(encode([REFRESH_SCHEMA,REFRESH_RULE_VERSION,observation.isoformat(),first.isoformat(),last_sunday.isoformat(),
                                 source_version,[row['fingerprint'] for row in batches]]).encode()).hexdigest()
        mondays = [first_monday+timedelta(days=i) for i in range(0,(last_sunday-first_monday).days,7)]
        if all(old['weeks'].get(day.isoformat(),{}).get('version')==version for day in mondays):
            return public_refresh(old)
        if prepared is None:
            events = latest_shipping_events(sources[0][0],sources[1][0],targets,observation,progress)
        else:
            events = {tuple(row[:3]):row[3] for row in prepared['events']}
        weeks = dict(old['weeks'])
        days = dict(old['days'])
        # 已从较早完整快照验证的准时发货仍有留证。新源缺行或缺时间时沿用证据。
        prior_versions = {weeks[week.isoformat()]['version'] for week in mondays if week.isoformat() in weeks}
        retained = 0
        for previous in sorted(prior_versions):
            audit = json.loads((root/previous/'audit.json').read_text(encoding='utf-8'))
            for row in audit['changes']:
                key = (row['channel'],row['order'],row['sku'])
                if key in targets and not events.get(key):
                    events[key] = row['new_shipping']
                    retained += 1
        changes = []
        for batch in batches:
            progress(f"重算{batch['assessment_date']}发货积分事实")
            effective,new_changes = _correct_batch(root,batch,events,version)
            day = batch['assessment_date']
            changes.extend(new_changes)
            if effective:
                days[day] = effective
            else:
                days.pop(day,None)
        for monday in mondays:
            a,b = monday.isoformat(),(monday+timedelta(days=6)).isoformat()
            week_changes = [entry for entry in changes if a<=entry['assessment_date']<=b]
            timely = sum(entry['new_status']=='准时发货' for entry in week_changes)
            weeks[a] = dict(end=b,version=version,source_date=observation.isoformat(),
                            corrected_rows=timely,updated_late_rows=len(week_changes)-timely)
        folder = root/version
        folder.mkdir(exist_ok=True)
        atomic_json(folder/'audit.json',dict(
            source_date=observation.isoformat(),sources=proof,first=first.isoformat(),last=last_sunday.isoformat(),
            targets=len(targets),found_events=len(events),retained_evidence=retained,changes=changes))
        active = dict(schema=REFRESH_SCHEMA,weeks=weeks,days=days,
                      version=sha256(encode([weeks,days]).encode()).hexdigest())
        atomic_json(root/'current.json',active)
        return public_refresh(active)
    finally:
        _release_lock(lock)


def feedback_ready(data_dir, first, last):
    import sqlite3
    from contextlib import closing

    path = (Path(data_dir)/'results.sqlite3').resolve()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as conn:
        return conn.execute("SELECT 1 FROM feedback_versions WHERE kind='period' AND start=? AND end=? LIMIT 1",
                            (first.isoformat(),last.isoformat())).fetchone() is not None


class WeeklyShippingSync:
    """按北京时间每日上午九点检查最近结束周，逐周留存回刷版本。"""
    def __init__(self,data_dir,config):
        from threading import Event
        self.data_dir = Path(data_dir)
        self.config = config
        self.stop = Event()
        self.thread = None

    def once(self,stamp):
        from .lan_publication import atomic_json
        from .scoring_policy import START

        config = self.config()
        if not config['enabled'] or stamp.hour<9:
            return
        observation=stamp.date()
        last=observation-timedelta(days=observation.weekday()+1)
        first=last-timedelta(days=6)
        if last<START:
            return
        root=refresh_root(self.data_dir)
        root.mkdir(parents=True,exist_ok=True)
        status=root/'schedule.json'

        def update(state, detail=''):
            atomic_json(status,dict(start=first.isoformat(),end=last.isoformat(),source_date=observation.isoformat(),
                                    checked_at=stamp.isoformat(),status=state,detail=detail))

        try:
            if not feedback_ready(self.data_dir,first,last):
                update('等待负反馈')
                return
            prior=read_refresh(self.data_dir)['weeks'].get(first.isoformat(),{})
            # 12月5日上午按要求重新校验当日最新源，后续每周成功一次。
            if prior and (observation!=date(2026,12,5) or prior['source_date']==observation.isoformat()):
                update('已生成')
                return
            update('正在回刷')
            run_refresh(self.data_dir,config,first,last,observation,lambda message:update('正在回刷',message))
            update('已生成')
        except (OSError,ValueError,RuntimeError):
            update('待完成','来源或发货日报尚未齐备，稍后重试')
        except Exception as exc:
            import logging
            logging.warning('周发货回刷未完成：%s',type(exc).__name__)
            update('待完成','回刷执行失败，稍后重试')

    def start(self):
        from threading import Thread
        from .automation import shanghai_clock

        def loop():
            while not self.stop.is_set():
                self.once(shanghai_clock())
                self.stop.wait(15*60)
        self.thread=Thread(target=loop,daemon=True,name='周发货回刷')
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(2)

