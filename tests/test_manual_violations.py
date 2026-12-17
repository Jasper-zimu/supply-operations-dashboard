import pytest,sqlite3
from app.storage import ResultStore
from app.manual_violations import ManualViolations

SUP={'supplier_no':'XNS-1','supplier_name':'甲','supplier_id':'1'}
def body(case,kind='price',confirmed='2026-10-10',supplier='XNS-1'):
    return dict(case_no=case,supplier_no=supplier,kind=kind,occurred_date=confirmed,confirmed_date=confirmed,confirmed_by='核定人',evidence_ref='审批记录-'+case,description='已核定事实',acknowledged=True)
def save(m,b,s=SUP):return m.commit(m.preview(b,s)['preview_id'])
def store(tmp):return ManualViolations(ResultStore(tmp/'db.sqlite3'),tmp/'manual',today='2027-02-01')

def test_separate_types_years_and_supplier_and_actual_confirmation(tmp_path):
    m=store(tmp_path);p=m.preview(body('a'),SUP);assert m.events()==[]
    a=m.commit(p['preview_id']);assert m.commit(p['preview_id'])['id']==a['id']
    save(m,body('b'));save(m,body('c'));save(m,body('s','shelf_life'))
    rows=m.summary('2026-10')['records'];assert [r['points'] for r in rows]==[10,10,20,10]
    assert sum(r['fine'] for r in rows)==4000 and m.summary('2026-10')['fine'] is None
    assert save(m,body('new',confirmed='2027-01-02'))['data']['case_no']=='new'
    assert m.summary('2027-01')['records'][0]['ordinal']==1

def test_month_is_confirmation_month_and_review_stales_on_prior_correction(tmp_path):
    m=store(tmp_path);b=body('a',confirmed='2026-11-08');b['occurred_date']='2026-10-30';save(m,b)
    assert not m.summary('2026-10')['records']
    r=m.review('2026-11','复核人','月度核对依据');assert m.summary('2026-11')['fine']==1000
    save(m,body('earlier',confirmed='2026-10-30'));assert m.summary('2026-11')['status']=='待重新核对'
    with pytest.raises(ValueError):m.for_report(r['id'],'XNS-1')

def test_corrections_void_and_zero_review_are_immutable(tmp_path):
    m=store(tmp_path);a=save(m,body('a'));b=body('a');b['corrects']=a['id'];b['change_reason']='核定凭据更正';b['evidence_ref']='新凭据';new=save(m,b)
    assert len(m.events())==2 and len(m.summary('2026-10')['records'])==1
    with pytest.raises(ValueError):save(m,b)
    p=m.preview_void(new['id'],'撤销核定','复核人','撤销依据');m.commit(p['preview_id'])
    assert m.summary('2026-10')['fine'] is None
    r=m.review('2026-10','复核人','无有效违规已核对');assert m.for_report(r['id'],'XNS-1')['fine']==0
    with pytest.raises(sqlite3.IntegrityError):
        with m.store.connect() as c:c.execute('DELETE FROM manual_violation_versions')

def test_preview_stale_future_or_client_amount_cannot_commit(tmp_path):
    m=store(tmp_path);p=m.preview(body('a'),SUP);save(m,body('b'))
    with pytest.raises(ValueError):m.commit(p['preview_id'])
    for bad in ({**body('x'),'fine':1},{**body('x'),'acknowledged':False},{**body('x'),'confirmed_date':'2028-01-01'},{**body('x'),'kind':'redline'}):
        with pytest.raises(ValueError):m.preview(bad,SUP)

def test_month_last_day_is_not_yet_a_complete_month(tmp_path):
    m=store(tmp_path);m.clock=lambda:__import__('datetime').date(2026,10,31)
    assert not m.summary('2026-10')['review_available']
    with pytest.raises(ValueError):m.review('2026-10','复核人','月末当日不能宣称完整')
    m.clock=lambda:__import__('datetime').date(2026,11,1)
    assert m.summary('2026-10')['review_available']
    m.review('2026-10','复核人','月后核对');assert m.summary('2026-10')['fine']==0

def test_moving_a_case_out_of_month_never_revives_old_empty_review(tmp_path):
    m=store(tmp_path);empty=m.review('2026-10','复核人','原无事件')
    a=save(m,body('a'));assert not m.summary('2026-10')['complete']
    b=body('a',confirmed='2026-11-08');b['occurred_date']='2026-10-10';b.update(corrects=a['id'],change_reason='核定日期更正')
    save(m,b)
    assert m.summary('2026-10')['status']=='待重新核对'
    with pytest.raises(ValueError):m.for_report(empty['id'],'XNS-1')

def test_api_preview_commit_review_and_export_only(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from app.server import create_app
    from io import BytesIO
    from openpyxl import load_workbook
    import app.server as server
    app=create_app(tmp_path);app.state.manual.clock=lambda:__import__('datetime').date(2027,2,1)
    monkeypatch.setattr(server,'supplier_reference',lambda *args:SUP)
    with TestClient(app,base_url='http://127.0.0.1') as c:
        assert c.get('/api/manual-violations').status_code==401
        c.headers['x-dashboard-token']=app.state.token
        p=c.post('/api/manual-violations/preview',json=body('a')).json();assert p['candidate']['fine']==1000
        assert c.get('/api/manual-violations').json()==[]
        v=c.post('/api/manual-violations/commit',json={'preview_id':p['preview_id']}).json();assert v['revision']==1
        assert c.get('/api/manual-violations/summary?month=2026-10').json()['fine'] is None
        assert c.post('/api/manual-violations/review',json={'month':'2026-10','reviewer':'复核人','evidence':'核对凭据','acknowledged':True}).status_code==200
        assert c.get('/api/manual-violations/summary?month=2026-10').json()['fine']==1000
        x=c.get('/api/manual-violations/export?month=2026-10');w=load_workbook(BytesIO(x.content),read_only=True)
        assert w['人工违规核定明细'].max_row==2 and w['更正撤销历史'].max_row==2;w.close()
        assert c.get('/api/assessment-ledger').json()['entries']==[]
