from pathlib import Path
import pytest

def test_run_reuses_only_certified_day_and_final_without_rewriting_files(tmp_path):
    from app.monthly_order_run import OrderRun
    folder=tmp_path/'run';spec={'month':'2026-10','sources':['x'],'engines':['same']}
    with OrderRun(folder,spec) as run:
        detail=folder/'day.json';detail.write_text('{"value":1}',encoding='utf-8')
        data=dict(details={'orders':str(detail)},value=1)
        run.save_day('timeliness','2026-10-01',data,[detail])
        run.save_final({'supplier_rows':[{'value':1}]},[detail])
        before=detail.stat().st_mtime_ns
    with OrderRun(folder,spec) as run:
        assert run.day('timeliness','2026-10-01')==data
        assert run.final()=={'supplier_rows':[{'value':1}]}
        assert detail.stat().st_mtime_ns==before
    with pytest.raises(ValueError,match='版本'):OrderRun(folder,{**spec,'sources':['changed']})

def test_incomplete_run_can_resume_but_tampered_child_cannot_be_reused(tmp_path):
    from app.monthly_order_run import OrderRun
    folder=tmp_path/'run';spec={'month':'2026-10'}
    with OrderRun(folder,spec) as run:
        detail=folder/'parquet';detail.write_bytes(b'original')
        run.save_day('refund','2026-09-01',{'value':1},[detail])
        assert run.final() is None
    with OrderRun(folder,spec) as run:
        assert run.day('refund','2026-09-01')=={'value':1}
        assert run.day('refund','2026-09-02') is None
        detail.write_bytes(b'changed')
        with pytest.raises(ValueError,match='明细'):run.day('refund','2026-09-01')

def test_uncertified_old_output_directory_is_never_adopted(tmp_path):
    from app.monthly_order_run import OrderRun
    (tmp_path/'保存结果.json').write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError):OrderRun(tmp_path,{'month':'2026-10'})

def test_empty_state_file_cannot_certify_preexisting_old_outputs(tmp_path):
    from app.monthly_order_run import OrderRun
    (tmp_path/'运行状态.sqlite3').touch();old=tmp_path/'旧输出.json';old.write_text('{"uncertified":true}',encoding='utf-8')
    with pytest.raises(ValueError,match='认证|状态'):OrderRun(tmp_path,{'month':'2026-10'})
    assert old.read_text(encoding='utf-8')=='{"uncertified":true}'
