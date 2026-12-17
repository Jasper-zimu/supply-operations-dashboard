
from datetime import date
from openpyxl import Workbook

def test_matches_order_without_blending_disjoint_sources(tmp_path):
    from app.weekly_shipping import latest_shipping_events
    first = tmp_path/'old.xlsx'
    second = tmp_path/'new.xlsx'
    fields = ['渠道订单编号','mtSku','采购渠道','支付时间','发货时间']
    key = ('1688','3316568595246043989','1770000360967499787')
    pay = '2026-11-20 10:00:00'
    for path, rows in [(first,[(key[1],key[2],key[0],pay,'2026-11-21 10:00:00')]),
                       (second,[(key[1],key[2],key[0],pay,'2026-11-23 10:00:00'),
                                (key[1],key[2],key[0],pay,'2026-11-22 10:00:00')])]:
        book=Workbook(write_only=True)
        sheet=book.create_sheet()
        sheet.append(fields)
        for row in rows: sheet.append(row)
        book.save(path)
    events = latest_shipping_events(first,second,{key:pay},date(2026,12,4))
    assert events == {key:'2026-11-22 10:00:00'}

def test_latest_pair_covers_whole_payment_window():
    from app.weekly_shipping import choose_order_pair
    def source(system,start,end):
        new='新' if system=='procurementV2Excel' else ''
        return {'key':f'env/prod/{system}/202612/04/order/export/file/{new}支付时间订单详情{start}-{end}.xlsx','last_modified':1}
    files=[source(system,lo,hi) for system in ['primateExcel','procurementV2Excel']
           for lo,hi in [('20261123','20261203'),('20261117','20261126'),('20261031','20261203')]]
    picked=choose_order_pair(files,date(2026,11,17),date(2026,11,26))
    assert all('20261117-20261126' in row['key'] for row in picked)

def test_status_requires_same_current_validation_version():
    from app.weekly_shipping import report_week_ready
    week = {'2026-11-23': {'end':'2026-11-29','version':'checked'}}
    assert not report_week_ready({'weeks':week,'version':'stale'}, {'weeks':week,'version':'new'}, '2026-11-23','2026-11-29')
    assert not report_week_ready({'weeks':{},'version':'new'}, {'weeks':{},'version':'new'}, '2026-11-23','2026-11-29')
    assert report_week_ready({'weeks':week,'version':'new'}, {'weeks':week,'version':'new'}, '2026-11-23','2026-11-29')

def test_evidence_requires_timely_event_and_preserves_raw_row():
    from app.weekly_shipping import correct_row, detail_key
    row = {'采购渠道':'1688','渠道订单编号':'order','mtSku':'sku','支付时间':'2026-11-20 10:00:00',
           '发货时间':'','备注状态':'延迟未发','identity':'partner','原行JSON':'raw'}
    events={detail_key(row):'2026-11-22 10:00:00'}
    revised=correct_row(row,events)
    assert revised['备注状态']=='准时发货'
    assert revised['发货判定时间']=='2026-11-22 10:00:00'
    assert revised['原行JSON']=='raw' and row['备注状态']=='延迟未发'
    assert correct_row(row,{detail_key(row):'2026-11-22 10:00:01'})['备注状态']=='超时发货'
    assert correct_row(row,{detail_key(row):'2026-11-20 09:59:59'}) is row

def test_saturday_inspection_waits_for_feedback_and_checks_latest_source(monkeypatch,tmp_path):
    from datetime import datetime
    import json
    from app import weekly_shipping as module
    calls=[]
    monkeypatch.setattr(module,'read_refresh',lambda _: {'weeks':{'2026-11-23':{'source_date':'2026-12-04'}}})
    monkeypatch.setattr(module,'run_refresh',lambda folder,config,first,last,obs,progress: calls.append((first,last,obs)))
    worker=module.WeeklyShippingSync(tmp_path,lambda: {'enabled':True})
    monkeypatch.setattr(module,'feedback_ready',lambda *args: False)
    worker.once(datetime.fromisoformat('2026-12-05T09:00:00+08:00'))
    status=module.refresh_root(tmp_path)/'schedule.json'
    assert not calls and json.loads(status.read_text(encoding='utf-8'))['status']=='等待负反馈'
    monkeypatch.setattr(module,'feedback_ready',lambda *args: True)
    worker.once(datetime.fromisoformat('2026-12-05T09:00:00+08:00'))
    assert calls==[(date(2026,11,23),date(2026,11,29),date(2026,12,5))]
    assert json.loads(status.read_text(encoding='utf-8'))['status']=='已生成'

def test_week_report_waits_while_newer_source_is_being_checked():
    from app.weekly_shipping import report_week_ready
    weeks={'2026-11-23':dict(end='2026-11-29',version='week',source_date='2026-12-04')}
    fresh={'weeks':weeks,'version':'published'}
    pending=dict(start='2026-11-23',end='2026-11-29',source_date='2026-12-05',status='正在回刷')
    assert not report_week_ready(fresh,fresh,'2026-11-23','2026-11-29',pending=pending)

def test_late_oss_evidence_updates_time_and_status_without_marking_timely():
    from app.weekly_shipping import correct_row, detail_key
    row = {'采购渠道':'1688','渠道订单编号':'order','mtSku':'sku','支付时间':'2026-11-17 17:51:29',
           '发货时间':'','备注状态':'延迟未发','identity':'partner','原行JSON':'raw'}
    changed=correct_row(row,{detail_key(row):'2026-11-20 07:59:59'})
    assert changed['备注状态']=='超时发货'
    assert changed['发货时间']==changed['发货判定时间']=='2026-11-20 07:59:59'
    assert changed['原行JSON']=='raw' and row['备注状态']=='延迟未发'
