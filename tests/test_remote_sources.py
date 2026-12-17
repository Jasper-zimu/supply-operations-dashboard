from pathlib import Path
import json
from openpyxl import Workbook
from app.remote_sources import RemoteSources
from app.xlsx_reader import iter_rows
from app.inputs import fingerprint
import pytest


def test_dashboard_uses_workbench_dm_without_legacy_oss_credentials(tmp_path, monkeypatch):
    import app.remote_sources as module
    from types import SimpleNamespace

    folder = tmp_path / 'automation'
    obsolete = folder / 'credentials/oss.json'
    obsolete.parent.mkdir(parents=True)
    obsolete.write_text('{}')
    bucket = SimpleNamespace(objects=lambda prefix: [
        SimpleNamespace(key=prefix + 'plan.xlsx', size=4, etag='"e"', last_modified=1),
        SimpleNamespace(key=prefix + 'plan.xlsx.done', size=1, etag='e', last_modified=1),
    ])
    monkeypatch.setattr(module, 'configured_bucket', lambda root: bucket, raising=False)
    monkeypatch.setattr(module, 'srm_credentials', lambda root: {'srm': 'unchanged'}, raising=False)

    remote = RemoteSources({'workbench_root': str(tmp_path)}, folder / 'sources')
    remote.connect()

    assert remote.bucket is bucket
    assert remote.pg == {'srm': 'unchanged'}
    assert remote.objects('prefix/') == [
        dict(key='prefix/plan.xlsx', size=4, etag='e', last_modified=1),
    ]


@pytest.mark.parametrize('changed_during_transfer', [False, True])
def test_dm_download_validates_object_and_preserves_cache(tmp_path, changed_during_transfer):
    from types import SimpleNamespace
    from hashlib import md5
    import shutil
    import oss2

    original = tmp_path / 'file.xlsx'
    excel(original, ['采购计划id'], [['one']])
    payload = original.read_bytes()
    etag = md5(payload).hexdigest()
    crc = oss2.utils.Crc64()
    crc.update(payload)
    calls = []

    class Bucket:
        def head_object(self, key):
            identity = 'changed' if changed_during_transfer and calls else etag
            return SimpleNamespace(etag=identity, content_length=len(payload))

        def get_object_to_file(self, key, filename, *, expected_size):
            assert expected_size == len(payload)
            calls.append(key)
            shutil.copyfile(original, filename)
            return SimpleNamespace(crc64=str(crc.crc))

    remote = RemoteSources({}, tmp_path / 'automation', bucket=Bucket())
    item = dict(key='example/file.xlsx', size=len(payload), etag=etag, last_modified=1)
    if changed_during_transfer:
        with pytest.raises(ConnectionError, match='下载期间源对象变化'):
            remote.acquire(item, lambda _: None)
        assert not list(remote.folder.rglob('*.source.json'))
        assert not list(remote.folder.rglob('*.part'))
    else:
        target, receipt = remote.acquire(item, lambda _: None)
        assert target.read_bytes() == payload
        assert receipt['role'] == 'dm'
        assert remote.acquire(item, lambda _: None) == (target, receipt)
        assert calls == [item['key']]


def excel(path,header,rows):
    path.parent.mkdir(parents=True,exist_ok=True);w=Workbook();w.active.append(header)
    for row in rows:w.active.append(row)
    w.save(path)


def test_daily_shortage_selects_business_supply_and_next_day_master_across_month(tmp_path):
    from datetime import date
    plan=tmp_path/'plan.xlsx';excel(plan,['采购计划id'],[['one']])
    mapping=tmp_path/'mapping.xlsx';excel(mapping,['供应商名称'],[['甲']]);history=tmp_path/'history.json';history.write_text('{}')
    seen=[]
    class Remote(RemoteSources):
        def objects(self,prefix):
            seen.append(prefix)
            return [dict(key=prefix+('new.xlsx' if prefix.endswith('/') else ''),size=10,etag='e',last_modified=1)]
        def acquire(self,obj,progress):return plan,{**obj,**fingerprint(plan,'oss')}
    r=Remote({'rules_path':str(plan)},tmp_path/'cache',bucket=object(),snapshot=lambda day,folder:(mapping,history))
    value=r.prepare('2026-11-01','shortage',lambda *_:None)
    assert value['business_date']==value['supply_date']=='2026-10-31'
    assert value['snapshot_date']=='2026-11-01'
    assert 'env/prod/goods/全量门店货源_2026-10-31' in seen
    assert 'hej_master_item/202611/01/' in seen


def test_prepare_orders_freezes_pair_correct_business_day_and_single_day_local(tmp_path):
    h=['渠道订单编号','mtSku','值'];old=tmp_path/'old.xlsx';new=tmp_path/'new.xlsx'
    excel(old,h,[['1','01','旧'],['1','旧SKU','同订单旧SKU不补'],['2','02','旧独有']]);excel(new,h,[['1','01','新1'],['1','01','新2']])
    objects=[]
    for side in ('primateExcel','procurementV2Excel'):
        for kind in ('支付时间订单详情','渠道下单时间订单详情'):
            objects.append(dict(key=f'env/prod/{side}/202610/29/order/export/file/'+('新' if side!='primateExcel' else '')+kind+'20261028-20261028.xlsx',size=10,etag='e',last_modified=1))
    class Remote(RemoteSources):
        def objects(self,prefix):return [o for o in objects if o['key'].startswith(prefix)]
        def acquire(self,obj,progress):
            path=new if 'procurementV2Excel' in obj['key'] else old
            return path,{**obj,**fingerprint(path,'oss')}
    mapping=tmp_path/'mapping.xlsx';excel(mapping,['供应商名称'],[['甲']]);history=tmp_path/'h.json';history.write_text('{}')
    remote=Remote({'rules_path':str(mapping)},tmp_path/'cache',bucket=object(),snapshot=lambda day,folder:(mapping,history))
    inputs=remote.prepare('2026-10-29','procurement',lambda *_:None)
    assert inputs['business_date']==inputs['local_orders_date']=='2026-10-28'
    assert inputs['observation_date']=='2026-10-29' and len(json.loads(Path(inputs['source_manifest_path']).read_text(encoding='utf-8'))['files'])==4
    assert [r['值'] for r in iter_rows(inputs['orders_path'],required=h)]==['新1','新2','旧独有']
    assert inputs['correction'] is False
    local_manifest = json.loads(Path(inputs['local_orders_path']).read_text(encoding='utf-8'))
    payment_manifest = json.loads(Path(inputs['orders_path']).read_text(encoding='utf-8'))
    assert set(local_manifest['eligible_channels']) == {'XIANXIA', '本地线下'}
    assert set(payment_manifest['eligible_channels']) == {'1688', 'PDD'}
    assert payment_manifest['keys'] == local_manifest['keys'] == ['渠道订单编号']
