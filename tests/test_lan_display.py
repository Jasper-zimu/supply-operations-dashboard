"""恢复界面所需只读展示字段，不改变保存结果。"""
import json
import sqlite3
from hashlib import sha256

from app.lan_snapshot import build_snapshot


def test_saved_display_fields_keep_dates_structure_and_whitelist(tmp_path):
    db = tmp_path / 'results.sqlite3'
    settings = tmp_path / 'settings.json'
    settings.write_text('{}', encoding='utf-8')
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE results(id TEXT, metric TEXT, business_date TEXT, revision INTEGER, data TEXT)')
        for metric, business in [('shortage','2026-11-11'),('timeliness','2026-11-09'),
                                 ('procurement','2026-11-11'),('refund','2026-10-13')]:
            data = dict(metrics=[
                dict(key='partner', label='集采商', parent='web', level=3, denominator=10, numerator=1, rate=.1),
                dict(key='link', amount='2.10', denominator=0, numerator=0, rate=None),
                dict(key='pending', amount='3.20', denominator=10, numerator=2, rate=.2),
                dict(key='local', amount='4.30'),
                dict(key='batch', numerator=3, denominator=10, rate=.3),
                dict(key='category:partner:链接异常:库存不足', label='库存不足', parent='partner', level=4,
                     numerator=1, denominator=10, rate=.1,
                     dimension=dict(identity='partner',category1='链接异常',category2='库存不足',path='D:/SECRET')),
                dict(key='category:partner:链接异常:库存不足_p0', p0=True, label='库存不足（P0）',
                     dimension=dict(identity='partner',category1='链接异常',category2='库存不足')),
                dict(key='private', label='SECRET', amount='999'),
                dict(key='category:partner:private', label='SECRET'),
            ], supplier_rows=[dict(identity='partner',supplier_no='001',supplier='甲',owner='乙')],
                owner_rows=[dict(identity='partner',owner='乙',p0=False,numerator=1,denominator=10,rate=.1,
                                 path='D:/SECRET'),dict(identity='link',owner='不应归属',rate=.2),
                            dict(identity='partner',owner='D:/SECRET',rate=.2)])
            c.execute('INSERT INTO results VALUES (?,?,?,?,?)', (metric,metric,business,1,json.dumps(data)))
    before=sha256(db.read_bytes()).hexdigest()
    snapshot=build_snapshot(db,settings,today='2026-11-12')
    assert all(row['dashboard_date']=='2026-11-12' for row in snapshot['days'])
    assert all(row['dashboard_date']=='2026-11-12' for row in snapshot['suppliers'])
    assert snapshot['metrics']['shortage']['batch']['rate']==.3
    assert snapshot['metrics']['procurement']['dashboard_date']=='2026-11-12'
    rows=snapshot['days'][0]['metrics']
    assert {'partner','link','pending','local','batch','category:partner:链接异常:库存不足',
            'category:partner:链接异常:库存不足_p0'}=={r['key'] for r in rows}
    category=next(r for r in rows if r['key'].startswith('category:'))
    assert category['dimension']==dict(identity='partner',category1='链接异常',category2='库存不足')
    assert category['parent']=='partner' and category['level']==4
    assert snapshot['days'][0]['owner_rows']==[dict(identity='partner',owner='乙',p0=False,
        numerator=1,denominator=10,rate=.1,amount=None)]
    assert 'SECRET' not in json.dumps(snapshot)
    assert sha256(db.read_bytes()).hexdigest()==before


def test_malicious_category_metadata_is_not_public(tmp_path):
    db=tmp_path/'results.sqlite3'
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE results(id TEXT, metric TEXT, business_date TEXT, revision INTEGER, data TEXT)')
        rows=[dict(key='category:partner:合法:名称',label='名称',
                   dimension=dict(identity='partner',category1='D:/SECRET',category2='名称')),
              dict(key='category:partner:正常:名称',label='名称',
                   dimension=dict(identity='private',category1='正常',category2='名称'))]
        c.execute('INSERT INTO results VALUES (?,?,?,?,?)',('a','shortage','2026-11-11',1,json.dumps(dict(metrics=rows))))
    assert build_snapshot(db,tmp_path/'none.json')['days'][0]['metrics']==[]
