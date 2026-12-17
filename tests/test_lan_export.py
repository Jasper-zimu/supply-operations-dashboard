from io import BytesIO
import json
from zipfile import ZipFile
import pytest


def assessment():
    return dict(month='2026-10',purpose='十月罚款参考金额',timeliness_basis='shipping48h',cohort_date='2026-11-11',order_observation='2026-11-03',supplier_count=1,total_fines='1.20',rows=[dict(supplier_no='000012345678901234567',supplier='=2+3',owner='甲',procurement='100.00',shortage_rate=0,timely_rate=None,refund_rate=0,feedback_scores=[5,4,3,2],feedback_deduction=0,feedback_reward=4,shortage_base=0,late_base=0,refund_base=0,manual_fine=0,redline_fine=0,fines=dict(shortage='0',timeliness='1.20',refund='0',feedback='0',total='1.20'),private_path='C:/private/password.json',raw='不得公开原声')])


def test_public_workbook_has_only_safe_fields_and_literal_ids_and_names():
    from app.lan_export import build_public_workbook,validate_workbook
    from openpyxl import load_workbook
    content=build_public_workbook(assessment());validate_workbook(content)
    wb=load_workbook(BytesIO(content),read_only=True,data_only=False)
    assert wb.sheetnames==['月度考核参考','口径说明']
    row=list(wb['月度考核参考'].values)[1]
    assert row[0]=='000012345678901234567' and row[1]=='=2+3'
    assert list(wb['月度考核参考'])[1][1].data_type=='s'
    assert row[4]==0 and row[5] is None
    with ZipFile(BytesIO(content)) as z:
        raw=b''.join(z.read(n) for n in z.namelist())
        assert b'C:/private' not in raw and '不得公开原声'.encode() not in raw


@pytest.mark.parametrize('content',[b'',b'PK\x03\x04truncated'])
def test_truncated_workbook_is_rejected(content):
    from app.lan_export import validate_workbook
    with pytest.raises(ValueError):validate_workbook(content)


def test_legacy_generation_cannot_download_full_private_workbook(tmp_path):
    from app.lan_publication import SnapshotPublisher,atomic_json
    from tests.test_lan_publication import config
    p=SnapshotPublisher(tmp_path,config(tmp_path),builder=lambda:{},automation_reader=lambda:{})
    version='a'*64;folder=p.generations/version;folder.mkdir()
    atomic_json(folder/'view.json',{'monthly_download_available':True})
    (folder/'monthly.xlsx').write_bytes(b'private-original')
    atomic_json(p.root/'current.json',{'generation':version})
    with pytest.raises(FileNotFoundError):p.download(version)
