import pytest,sqlite3
from app.feedback_binding import bind_period,BindingStore
from app.feedback import FeedbackStore
from app.storage import ResultStore
from tests.test_feedback import content

def row(no,name,begin='2026-01-01',end=None,status=2,deleted=0):
    return dict(supplier_no=no,supplier_id=no,supplier_name=name,valid_from=begin,valid_to=end,cooperation_status=status,deleted=deleted,version=1,responsible_person='负责人')

def data():return dict(id='v',start='2026-10-12',end='2026-10-18',kind='period',data=dict(usable_week=True,scores=[dict(code='甲',score='0')]))

def test_period_end_boundary_default_zero_and_outside():
    history=[row('1','甲'),row('2','乙',begin='2026-10-18T23:00:00'),row('3','丙',end='2026-10-19T00:00:00'),row('3','丙',begin='2026-10-19T00:00:00',status=4),row('empty','空区间',begin='2026-10-09',end='2026-10-09')]
    r=bind_period(data(),history);assert len(r['records'])==3
    assert r['records'][0]['score']=='0' and r['records'][0]['week_points']=='-5' and r['records'][0]['proposed_fine']=='2000.00'
    assert r['records'][1]['score']=='5' and r['records'][1]['week_points']=='2'
    v=data();v['data']['usable_week']=False
    # 周资格必须由真实日期决定，不信任保存的标签。
    v['start']='2026-10-01';v['end']='2026-10-11'
    assert bind_period(v,history)['records'][0]['proposed_fine'] is None

def test_unknown_or_conflicting_identity_never_defaults_or_picks_one():
    with pytest.raises(ValueError):bind_period(data(),[row('1','乙')])
    with pytest.raises(ValueError):bind_period(data(),[row('1','甲'),row('2','甲')])
    with pytest.raises(ValueError):bind_period(data(),[row('1','甲'),row('1','甲')])
    with pytest.raises(ValueError):bind_period(data(),[row('1','甲',end='2026-10-10'),row('2','乙')])

def test_later_name_proves_identity_but_cannot_change_period_end_scope():
    r=bind_period(data(),[row('1','旧名',end='2026-10-20'),row('1','甲',begin='2026-10-20',status=4),row('2','乙')])
    assert r['actual_count']==1 and r['records'][0]['score']=='0'
    r=bind_period(data(),[row('1','甲',begin='2026-10-20'),row('2','乙')])
    assert r['actual_count']==0 and r['outside_count']==1
    v=data();v['start']='2026-09-14';v['end']='2026-09-20'
    with pytest.raises(ValueError):bind_period(v,[row('1','甲')])

def test_binding_is_immutable_versioned_and_idempotent(tmp_path):
    s=ResultStore(tmp_path/'db.sqlite3');f=FeedbackStore(s,tmp_path/'feedback');v=f.commit(f.preview(content(),'2026-10-12','2026-10-18','period','a.xlsx')['preview_id']);b=BindingStore(s,f,tmp_path/'bindings')
    first=b.save(v['id'],[row('1','甲')]);assert b.save(v['id'],[row('1','甲')])['id']==first['id']
    second=b.save(v['id'],[row('1','甲'),row('2','乙')]);assert second['revision']==2 and b.get(first['id'])['data']['roster_count']==1
    with pytest.raises(sqlite3.IntegrityError):
        with s.connect() as c:c.execute("DELETE FROM feedback_bindings")


def test_binding_api_only_server_roster_and_export(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from app.server import create_app
    from io import BytesIO
    from openpyxl import load_workbook
    app=create_app(tmp_path)
    monkeypatch.setattr(app.state.bindings,'acquire',lambda identity,config:app.state.bindings.save(identity,[row('1','甲'),row('2','乙')]))
    with TestClient(app,base_url='http://127.0.0.1') as c:
        c.headers['x-dashboard-token']=app.state.token;f=app.state.feedback
        v=f.commit(f.preview(content(),'2026-10-12','2026-10-18','period','a.xlsx')['preview_id'])
        endpoint='/api/feedback/'+v['id']+'/binding'
        assert c.get(endpoint).json() is None
        assert c.post(endpoint,json={'score':5}).status_code==400
        b=c.post(endpoint,json={}).json();assert b['data']['default_count']==1 and not b['data']['posted']
        assert c.get(endpoint).json()['id']==b['id']
        response=c.get('/api/feedback-bindings/'+b['id']+'/export');w=load_workbook(BytesIO(response.content),read_only=True)
        assert w['期末考核名单'].max_row==3;w.close()
        assert c.get('/api/assessment-ledger').json()['entries']==[]
