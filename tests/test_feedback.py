from io import BytesIO
from openpyxl import Workbook,load_workbook
from app.storage import ResultStore
from app.feedback import FeedbackStore
import pytest

def content(score=0,code='甲',period='10.12-10.18',spu='0012345678901234567'):
    w=Workbook();s=w.active;s.title='10.12-18供应商得分';s.append(['考核周期','供应商代号','最终得分','负反馈量']);s.append([period,code,score,3])
    d=w.create_sheet('原声示例');d.append(['周期','供应商代号','商品名称','SPU','反馈内容']);d.append([period,code,'商品',spu,'示例，不能代表全部反馈'])
    b=BytesIO();w.save(b);return b.getvalue()

def store(tmp_path):return FeedbackStore(ResultStore(tmp_path/'db.sqlite3'),tmp_path/'feedback')

def test_zero_default_five_only_when_scope_known_and_versions(tmp_path):
    f=store(tmp_path);p=f.preview(content(),'2026-10-12','2026-10-18','period','评分.xlsx')
    assert p['score_count']==1 and p['example_count']==1 and p['usable_week'] is True
    assert f.versions()==[]
    v=f.commit(p['preview_id']);assert f.commit(p['preview_id'])['id']==v['id']
    assert f.lookup(v['id'],'甲',eligible=True)['score']=='0'
    assert f.lookup(v['id'],'乙',eligible=True)['score']=='5'
    assert f.lookup(v['id'],'乙',eligible=False)['score'] is None
    assert f.lookup(None,'乙',eligible=True)['score'] is None
    q=f.preview(content(3,'乙'),'2026-10-12','2026-10-18','period','新版.xlsx');new=f.commit(q['preview_id'])
    assert new['revision']==2 and f.latest('period','2026-10-12','2026-10-18')['id']==new['id']
    assert f.lookup(new['id'],'甲',eligible=True)['score']=='5'
    assert f.lookup(v['id'],'甲',eligible=True)['score']=='0'
    path=f.export(v['id']);w=load_workbook(path,read_only=True);assert '0012345678901234567' in str(list(w['原声示例'].values));w.close()

@pytest.mark.parametrize('kwargs',[{'score':None},{'score':6},{'period':'10.1-10.11'},{'spu':12345678901234567},{'spu':1.5}])
def test_bad_input_never_replaces_successful_version(tmp_path,kwargs):
    f=store(tmp_path);v=f.commit(f.preview(content(),'2026-10-12','2026-10-18','period','a.xlsx')['preview_id'])
    with pytest.raises(ValueError):f.preview(content(**kwargs),'2026-10-12','2026-10-18','period','bad.xlsx')
    assert f.latest('period','2026-10-12','2026-10-18')['id']==v['id']

def test_period_is_not_month_or_natural_week_and_year_not_guessed(tmp_path):
    f=store(tmp_path)
    p=f.preview(content(period='10.1-10.11'),'2026-10-01','2026-10-11','period','sample.xlsx');assert p['usable_week'] is False
    with pytest.raises(ValueError):f.preview(content(period='10.1-10.11'),'2026-10-01','2026-10-11','month','bad.xlsx')
    with pytest.raises(ValueError):f.preview(content(period='2025.10.12-2025.10.18'),'2026-10-12','2026-10-18','period','bad.xlsx')

def test_commit_checks_original_and_storage_is_immutable(tmp_path):
    import sqlite3
    f=store(tmp_path);p=f.preview(content(),'2026-10-12','2026-10-18','period','a.xlsx')
    raw=f.directory/(p['preview_id']+'.xlsx');raw.write_bytes(b'changed')
    with pytest.raises(ValueError):f.commit(p['preview_id'])
    assert f.versions()==[]
    p=f.preview(content(),'2026-10-12','2026-10-18','period','b.xlsx');f.commit(p['preview_id'])
    with pytest.raises(sqlite3.IntegrityError):
        with f.store.connect() as c:c.execute("UPDATE feedback_versions SET filename='bad'")


def test_dates_use_one_canonical_key_and_cannot_split_revisions(tmp_path):
    f=store(tmp_path)
    with pytest.raises(ValueError):f.preview(content(),'20261012','20261018','period','compact.xlsx')
    assert f.versions()==[]


def test_compact_period_uses_selected_dates_without_rewriting_source(tmp_path):
    f = store(tmp_path)
    raw = content(period='1109-1115')
    preview = f.preview(raw, '2026-11-09', '2026-11-15', 'period', '历史评分.xlsx')
    version = f.commit(preview['preview_id'])
    assert f.get(version['id'])['data']['scores'][0]['raw']['考核周期'] == '1109-1115'
    with pytest.raises(ValueError):
        f.preview(raw, '2026-11-16', '2026-11-22', 'period', '错期评分.xlsx')


def multi_period_content():
    from zipfile import ZipFile,ZIP_DEFLATED
    import re
    w=Workbook();w.remove(w.active)
    for period,code,score in [('10.12-10.18','甲',0),('10.19-10.25','乙',4)]:
        s=w.create_sheet(period+'评分');s.append(['考核周期','供应商代号','最终得分']);s.append([period,code,score])
        s=w.create_sheet(period+'原声');s.append(['周期','供应商代号','商品名称','SPU','反馈内容']);s.append([period,code,'商品','0012345678901234567','原声'])
    b=BytesIO();w.save(b);out=BytesIO()
    with ZipFile(BytesIO(b.getvalue())) as z,ZipFile(out,'w',ZIP_DEFLATED) as target:
        for item in z.infolist():
            data=z.read(item.filename)
            if item.filename.startswith('xl/worksheets/') and item.filename.endswith('.xml'):data=re.sub(rb'<dimension ref="[^"]+"\s*/>',b'<dimension ref="A1"/>',data)
            target.writestr(item,data)
    return out.getvalue()


def test_multi_period_source_selects_exact_period_and_ignores_wrong_dimensions(tmp_path):
    f=store(tmp_path);raw=multi_period_content()
    for start,end,code,score in [('2026-10-12','2026-10-18','甲','0'),('2026-10-19','2026-10-25','乙','4')]:
        p=f.preview(raw,start,end,'period','多期.xlsx');assert p['score_count']==1 and p['example_count']==1
        v=f.commit(p['preview_id']);d=f.get(v['id'])['data']
        assert d['scores'][0]['code']==code and d['scores'][0]['score']==score
        assert d['examples'][0]['code']==code and len(d['selected_sheets'])==2
    assert len(f.versions())==2
    with pytest.raises(ValueError):f.preview(raw,'2026-10-01','2026-10-11','period','多期.xlsx')


def test_mixed_period_sheet_cannot_publish_only_matching_rows(tmp_path):
    w=load_workbook(BytesIO(content()))
    w.worksheets[0].append(['10.19-10.25','乙',4,1]);b=BytesIO();w.save(b);w.close()
    f=store(tmp_path)
    with pytest.raises(ValueError,match='混有不同周期'):f.preview(b.getvalue(),'2026-10-12','2026-10-18','period','混期.xlsx')
    assert f.versions()==[]


def test_empty_examples_allowed_only_when_single_period_is_unambiguous(tmp_path):
    for raw,multiple in [(content(),False),(multi_period_content(),True)]:
        w=load_workbook(BytesIO(raw));w.worksheets[1].delete_rows(2,w.worksheets[1].max_row);b=BytesIO();w.save(b);w.close()
        f=store(tmp_path/('multi' if multiple else 'single'))
        if multiple:
            with pytest.raises(ValueError):f.preview(b.getvalue(),'2026-10-12','2026-10-18','period','多期空原声.xlsx')
        else:assert f.preview(b.getvalue(),'2026-10-12','2026-10-18','period','空原声.xlsx')['example_count']==0
