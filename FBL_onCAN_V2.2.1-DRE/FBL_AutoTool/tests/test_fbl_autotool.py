"""Unit & real-artifact tests for standalone FBL_AutoTool."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
FBL_DIR = TOOL_DIR.parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from config_store import (  # noqa: E402
    FLASH_MODES,
    ConfigStore,
    evaluate_f195_version_date,
    is_esk_blank,
    is_recommended_cross_1113_mode,
)
from gac_bin_parser import (  # noqa: E402
    parse_app_bin,
    parse_flash_driver_bin,
    validate_flash_files,
)
from report_parser import is_report_xml_complete, parse_fbl_report_xml  # noqa: E402
from zcu_uds_client import compute_zcu_seed_key  # noqa: E402


REAL_RELEASE_DIR = Path(
    r"D:\recording\AI_tool\AI_Analysis_PR\temp_files\AY5T_ZSW_PT1_23_03_261127_master_C0_ToGAC"
)
REAL_DLL = FBL_DIR / "GAC_ZCU_GENERATE_SA_new.dll"
REAL_CFG = FBL_DIR / "FBL_test_ver100_v16.cfg"


def test_seed_key_matches_live_fbl_logs():
    """Verified against real 2026-12-03 ZCU FBL .asc logs."""
    assert compute_zcu_seed_key(bytes.fromhex("659AEDD6"), 0x11) == bytes.fromhex("E841450F")
    assert compute_zcu_seed_key(bytes.fromhex("48DB0724"), 0x11) == bytes.fromhex("67ED3069")
    assert compute_zcu_seed_key(bytes.fromhex("EF8C9032"), 0x11) == bytes.fromhex("C049EE6B")
    assert compute_zcu_seed_key(bytes.fromhex("00000000"), 0x03) == bytes.fromhex("00000000")


def test_f195_version_date_cutoff():
    d_old = evaluate_f195_version_date("AY5-PT1_2-02-261112R")
    assert d_old.parsed_yymmdd == 261112
    assert d_old.is_before_cutoff is True

    d_exact = evaluate_f195_version_date("AY5-PT1_2-03-261113R")
    assert d_exact.parsed_yymmdd == 261113
    assert d_exact.is_before_cutoff is False

    d_new = evaluate_f195_version_date("AY5-PT1_2-03-261127R")
    assert d_new.parsed_yymmdd == 261127
    assert d_new.is_before_cutoff is False

    d_unknown = evaluate_f195_version_date("CUSTOM_DEV_BUILD")
    assert d_unknown.is_before_cutoff is None


def test_config_store_persistence_and_esk_backup(tmp_path: Path):
    store = ConfigStore(config_path=tmp_path / "cfg.json", backup_dir=tmp_path / "esks")
    cfg = store.load()
    assert cfg["bus_type"] == "CANFD"
    assert cfg["zcu_type"] == "ZCUP"
    assert cfg["flash_mode"] == "ota_x1"
    assert cfg["esk_policy"] == "force"
    assert "ota_x2" not in FLASH_MODES
    assert is_recommended_cross_1113_mode("ota_x1") is True
    assert is_recommended_cross_1113_mode("normal_x2") is True
    assert is_recommended_cross_1113_mode("normal_x1") is False

    # Legacy config with removed ota_x2 / auto esk_policy migrates cleanly
    (tmp_path / "cfg.json").write_text('{"flash_mode": "ota_x2", "esk_policy": "auto"}', encoding="utf-8")
    migrated = store.load()
    assert migrated["flash_mode"] == "ota_x1"
    assert migrated["esk_policy"] == "force"

    cfg["zcu_type"] = "ZCUD"
    cfg["bus_type"] = "CANFD_DLC8"
    cfg["slots"]["ZCUD"]["app_file"] = r"C:\tmp\OTA_dev_AY5T_zcud.bin"
    store.save(cfg)

    reloaded = store.load()
    assert reloaded["zcu_type"] == "ZCUD"
    assert reloaded["bus_type"] == "CANFD_DLC8"
    assert reloaded["slots"]["ZCUD"]["app_file"] == r"C:\tmp\OTA_dev_AY5T_zcud.bin"

    bp = store.save_esk_backup(
        zcu_type="ZCUP",
        esk_hex="01 23 45 67 89 AB CD EF 10 20 30 40 50 60 70 80",
        part_number="8047005CVN0400",
        supplier_sw_version="AY5-PT1_2-02-261110R",
        vin="LMGAY5TM0PT100001",
    )
    assert bp.is_file()
    items = store.list_esk_backups()
    assert len(items) == 1
    assert items[0]["is_blank"] is False
    assert is_esk_blank("00 " * 16) is True
    assert is_esk_blank("FF " * 16) is True
    assert is_esk_blank("00 11 22 33 44 55 66 77 88 99 AA BB CC DD EE FF") is True
    assert is_esk_blank("01 02 03 04 05 06 07 08 09 0A 0B 0C 0D 0E 0F 10") is False


@pytest.mark.skipif(not REAL_RELEASE_DIR.is_dir(), reason="Real ZCU bin package not present")
def test_real_bin_parsing_and_three_layer_validation(tmp_path: Path):
    zcup_drv = str(REAL_RELEASE_DIR / "ZCUP" / "bin-gi" / "OTA_dev_FlashDrv_zcup.bin")
    zcup_drv_rel = str(REAL_RELEASE_DIR / "ZCUP" / "bin-gi" / "OTA_FlashDrv_zcup.bin")
    zcup_app = str(REAL_RELEASE_DIR / "ZCUP" / "bin-gi" / "OTA_dev_AY5T_zcup.bin")
    zcup_app_rel = str(REAL_RELEASE_DIR / "ZCUP" / "bin-gi" / "OTA_AY5T_zcup.bin")
    zcud_drv = str(REAL_RELEASE_DIR / "ZCUD" / "bin-gi" / "OTA_dev_FlashDrv_zcud.bin")
    zcud_app = str(REAL_RELEASE_DIR / "ZCUD" / "bin-gi" / "OTA_dev_AY5T_zcud.bin")
    zcup_fbl_app = str(REAL_RELEASE_DIR / "ZCUP" / "bin-gi" / "OTA_dev_fbl_AY5T_zcup.bin")

    # 1. Binary header parsing
    di_p = parse_flash_driver_bin(zcup_drv)
    assert di_p.header_magic == "RP" and di_p.detected_zcu_by_header == "ZCUP"
    assert di_p.driver_target_app_addr == 0xA0000000

    di_d = parse_flash_driver_bin(zcud_drv)
    assert di_d.header_magic == "LD" and di_d.detected_zcu_by_header == "ZCUD"

    ai_p = parse_app_bin(zcup_app)
    assert ai_p.part_number == "8047005CVN0400" and ai_p.detected_zcu_by_header == "ZCUP"
    assert ai_p.crc32 == 0x494BC1FB

    ai_d = parse_app_bin(zcud_app)
    assert ai_d.part_number == "8047004CVN0400" and ai_d.detected_zcu_by_header == "ZCUD"

    # 2. Clean ZCUP dev pass (no hard errors, no soft warnings)
    v_ok = validate_flash_files(
        zcu_type="ZCUP",
        flash_driver_path=zcup_drv,
        app_path=zcup_app,
        security_dll_path=str(REAL_DLL),
        canoe_cfg_path=str(REAL_CFG),
    )
    assert v_ok.ok_to_proceed is True
    assert not v_ok.hard_errors
    assert not v_ok.soft_warnings

    # 3. L1 Hard Block: ZCUD selected with ZCUP files
    v_cross = validate_flash_files(
        zcu_type="ZCUD",
        flash_driver_path=zcup_drv,
        app_path=zcup_app,
        security_dll_path=str(REAL_DLL),
    )
    assert v_cross.ok_to_proceed is False
    assert len(v_cross.hard_errors) >= 2

    # 4. L1 Hard Block even if a ZCUP file is renamed to look like ZCUD!
    fake_zcud_app = tmp_path / "OTA_dev_AY5T_zcud.bin"
    shutil.copy2(zcup_app, fake_zcud_app)
    v_renamed = validate_flash_files(
        zcu_type="ZCUD",
        flash_driver_path=zcud_drv,
        app_path=str(fake_zcud_app),
        security_dll_path=str(REAL_DLL),
    )
    assert v_renamed.ok_to_proceed is False
    assert any("二进制头防错阻断" in e for e in v_renamed.hard_errors)

    # 5. L2 Soft Warning: non-whitelist file (e.g. OTA_dev_fbl_AY5T_zcup.bin)
    v_non_wl = validate_flash_files(
        zcu_type="ZCUP",
        flash_driver_path=zcup_drv,
        app_path=zcup_fbl_app,
        security_dll_path=str(REAL_DLL),
    )
    assert v_non_wl.ok_to_proceed is True
    assert any("不在 ZCUP 标准清单" in w for w in v_non_wl.soft_warnings)

    # 6. L2 Soft Warning: dev FlashDriver paired with non-dev App (address mismatch)
    v_pair = validate_flash_files(
        zcu_type="ZCUP",
        flash_driver_path=zcup_drv,
        app_path=zcup_app_rel,
        security_dll_path=str(REAL_DLL),
    )
    assert v_pair.ok_to_proceed is True
    assert any("地址区间疑似不配对" in w for w in v_pair.soft_warnings)

    # 7. Clean ZCUP non-dev release pair passes with zero warnings
    v_rel_ok = validate_flash_files(
        zcu_type="ZCUP",
        flash_driver_path=zcup_drv_rel,
        app_path=zcup_app_rel,
        security_dll_path=str(REAL_DLL),
    )
    assert v_rel_ok.ok_to_proceed is True
    assert not v_rel_ok.soft_warnings


def test_real_report_xml_parsing_and_stmin_filtering():
    normal_xml = FBL_DIR / "Report" / "2026-12-03__10-24-44" / "GACFBLTest_report.xml"
    ota_xml = FBL_DIR / "Report" / "2026-12-03__10-33-37" / "GACFBLTest_report.xml"
    fail_xml = FBL_DIR / "Report" / "2026-12-03__10-22-49" / "GACFBLTest_report.xml"

    assert is_report_xml_complete(str(normal_xml)) is True
    r_norm = parse_fbl_report_xml(str(normal_xml), filter_stmin_fail=True, expect_ota_sync=False)
    assert r_norm.raw_verdict == "fail"
    assert r_norm.effective_passed is True
    assert len(r_norm.filtered_stmin_items) == 1
    assert not r_norm.real_failures
    assert r_norm.post_sw_version.endswith("S.F00")

    r_norm_unfiltered = parse_fbl_report_xml(str(normal_xml), filter_stmin_fail=False)
    assert r_norm_unfiltered.effective_passed is False

    r_ota = parse_fbl_report_xml(str(ota_xml), filter_stmin_fail=True, expect_ota_sync=True)
    assert r_ota.raw_verdict == "fail"
    assert r_ota.effective_passed is True
    assert r_ota.ota_sync_marker is True
    assert len(r_ota.filtered_stmin_items) == 1

    r_fail = parse_fbl_report_xml(str(fail_xml), filter_stmin_fail=True)
    assert r_fail.effective_passed is False
    assert len(r_fail.real_failures) >= 1
    assert any("7F 27 35" in f.nrc_hint or "密钥" in f.nrc_hint or "DLL" in f.nrc_hint for f in r_fail.real_failures)
