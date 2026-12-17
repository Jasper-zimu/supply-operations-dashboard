from pathlib import Path
import shutil
import pytest
from tests.test_shortage import ShortageFixture
from app.inputs import validate_inputs

def fixture():
    f=ShortageFixture();f.setUp();return f

def test_explicit_daily_supply_uses_business_day_while_master_remains_next_day():
    f=fixture()
    try:
        p=f.root/'全量门店货源_2026-10-22.xlsx';shutil.copy2(f.inputs['supply_path'],p)
        value={**f.inputs,'supply_path':str(p),'supply_date':'2026-10-22'}
        assert validate_inputs(value)['supply_date']=='2026-10-22'
    finally:f.temp.cleanup()

def test_daily_policy_rejects_tomorrow_supply_instead_of_silently_mixing_dates():
    f=fixture()
    try:
        p=f.root/'全量门店货源_2026-10-23.xlsx';shutil.copy2(f.inputs['supply_path'],p)
        with pytest.raises(ValueError,match='supply|货源'):
            validate_inputs({**f.inputs,'supply_path':str(p),'supply_date':'2026-10-22'})
        with pytest.raises(ValueError,match='业务日|货源'):
            validate_inputs({**f.inputs,'supply_date':'2026-10-23'})
    finally:f.temp.cleanup()

def test_legacy_month_inputs_without_supply_date_still_require_next_day_supply():
    f=fixture()
    try:
        p=f.root/'全量门店货源_2026-10-22.xlsx';shutil.copy2(f.inputs['supply_path'],p)
        with pytest.raises(ValueError):validate_inputs({**f.inputs,'supply_path':str(p)})
        assert validate_inputs(f.inputs)['snapshot_date']=='2026-10-23'
    finally:f.temp.cleanup()

def test_manual_api_defaults_to_business_day_supply_and_rejects_next_day_file():
    from app.server import create_app
    from fastapi.testclient import TestClient
    f=fixture()
    try:
        app=create_app(f.root/'data');c=TestClient(app,base_url='http://127.0.0.1');h={'X-Dashboard-Token':app.state.token}
        p=f.root/'全量门店货源_2026-10-23.xlsx';shutil.copy2(f.inputs['supply_path'],p)
        assert c.post('/api/jobs',headers=h,json={**f.inputs,'supply_path':str(p)}).status_code==400
        good=c.post('/api/jobs',headers=h,json=f.inputs);assert good.status_code==200,good.text
        assert good.json()['inputs']['supply_date']==f.inputs['business_date']
    finally:f.temp.cleanup()
