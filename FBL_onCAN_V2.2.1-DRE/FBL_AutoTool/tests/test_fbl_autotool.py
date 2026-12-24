"""Unit & real-artifact tests for standalone FBL_AutoTool."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from unittest.mock import MagicMock, patch

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
FBL_DIR = TOOL_DIR.parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

import canoe_fbl_driver  # noqa: E402
from canoe_fbl_driver import (  # noqa: E402
    CANOE_FBL_APP_NAME,
    CanoeFblDriver,
    FdxClient,
    prepare_fdx_runner_files,
)
from config_store import (  # noqa: E402
    FLASH_MODES,
    ConfigStore,
    evaluate_f195_version_date,
    is_crossing_1113,
    is_esk_blank,
    is_recommended_cross_1113_mode,
)
from gac_bin_parser import (  # noqa: E402
    BinFileInfo,
    check_cross_1113_dev_requirement,
    infer_zcu_from_files,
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
    store = ConfigStore(config_path=tmp_path / "cfg.json", backup_dir=tmp_path / "esks", project_dir=FBL_DIR)
    cfg = store.load()
    assert cfg["bus_type"] == "CANFD"
    assert cfg["zcu_type"] == "ZCUP"
    assert cfg["flash_mode"] == "normal_x2"
    assert cfg["esk_policy"] == "force"
    assert cfg["auto_sync_canoe_channel"] is True
    assert "ota_x1" not in FLASH_MODES
    assert "ota_x2" not in FLASH_MODES
    assert list(FLASH_MODES.keys()) == ["normal_x2", "normal_x1"]
    assert is_recommended_cross_1113_mode("normal_x2") is True
    assert is_recommended_cross_1113_mode("normal_x1") is False

    # Legacy config with removed ota_x1 / auto esk_policy & stale PC paths heals cleanly
    (tmp_path / "cfg.json").write_text(
        '{"flash_mode": "ota_x1", "esk_policy": "auto", '
        '"canoe_cfg_path": "Z:\\\\nonexistent\\\\FBL_test_ver100_v16.cfg", '
        '"slots": {"ZCUD": {"security_dll": "Z:\\\\nonexistent\\\\SA.dll"}}}',
        encoding="utf-8",
    )
    migrated = store.load()
    assert migrated["flash_mode"] == "normal_x2"
    assert migrated["esk_policy"] == "force"
    assert migrated["canoe_cfg_path"] == str(REAL_CFG)
    assert migrated["slots"]["ZCUD"]["security_dll"] == str(REAL_DLL)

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
    assert items[0]["vehicle_id"] == "ZCUP"
    assert items[0]["is_blank"] is False

    # User edits vehicle_id (车号) to PVL027 and persists to JSON
    updated_veh = store.update_esk_backup_vehicle_id(items[0]["file_path"], "PVL027")
    assert updated_veh == "PVL027"
    assert store.list_esk_backups()[0]["vehicle_id"] == "PVL027"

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
    assert ai_p.supplier_sw_version == "AY5_PT1-2_03_261127R"
    assert ai_p.is_dev_package is True

    ai_d = parse_app_bin(zcud_app)
    assert ai_d.part_number == "8047004CVN0400" and ai_d.detected_zcu_by_header == "ZCUD"
    assert ai_d.supplier_sw_version == "AY5_PT1-2_03_261127L"

    # Auto-detect ZCUD/ZCUP from files + detect left/right mix-up
    inf_d = infer_zcu_from_files(zcud_drv, zcud_app)
    assert inf_d.conflict is False and inf_d.inferred_zcu == "ZCUD"
    inf_mix = infer_zcu_from_files(zcud_drv, zcup_app)
    assert inf_mix.conflict is True and "左右域混选" in inf_mix.conflict_message
    v_mix = validate_flash_files(
        zcu_type="ZCUD",
        flash_driver_path=zcud_drv,
        app_path=zcup_app,
        security_dll_path=str(REAL_DLL),
    )
    assert v_mix.ok_to_proceed is False
    assert any("左右域混选阻断" in e for e in v_mix.hard_errors)

    # Bidirectional 2026-11-13 crossing dev-package warnings (10.29 -> 11.27 and 11.27 -> 10.29)
    drv_rel = parse_flash_driver_bin(zcup_drv_rel)
    app_rel = parse_app_bin(zcup_app_rel)
    assert app_rel.is_dev_package is False
    # 10.29 -> 11.27 with non-dev triggers warning; with dev passes
    warn_up = check_cross_1113_dev_requirement("AY5_PT1-1_08_261029R", drv_rel, app_rel)
    assert warn_up is not None and "2026-11-13" in warn_up and "带 dev" in warn_up
    assert check_cross_1113_dev_requirement("AY5_PT1-1_08_261029R", di_p, ai_p) is None
    # Same side of 11.13 (11.27 -> 11.27) with non-dev does NOT trigger cross-11.13 warning
    assert check_cross_1113_dev_requirement("AY5_PT1-2_03_261127R", drv_rel, app_rel) is None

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


def test_bidirectional_cross_1113_downgrade_requires_dev():
    assert is_crossing_1113(261029, 261127) is True
    assert is_crossing_1113(261127, 261029) is True
    assert is_crossing_1113(261113, 261127) is False
    assert is_crossing_1113(261020, 261112) is False

    # Downgrade 11.27 -> 10.29 with non-dev App must warn
    drv_non_dev = BinFileInfo(
        role="flash_driver", path="OTA_FlashDrv_zcup.bin", file_name="OTA_FlashDrv_zcup.bin",
        file_size=73, exists=True, is_dev_name=False, is_dev_binary=False,
    )
    app_non_dev_old = BinFileInfo(
        role="app", path="OTA_AY5T_zcup.bin", file_name="OTA_AY5T_zcup.bin",
        file_size=3800000, exists=True, supplier_sw_version="AY5_PT1-1_08_261029R",
        is_dev_name=False, is_dev_binary=False,
    )
    warn_down = check_cross_1113_dev_requirement("AY5_PT1-2_03_261127R", drv_non_dev, app_non_dev_old)
    assert warn_down is not None and "降级/回退" in warn_down and "带 dev" in warn_down


def test_fdx_protocol_runner_files_and_isolated_channel_sync(tmp_path: Path):
    """Verifies FDX packet framing, runner config generation without touching original .cfg, and isolated /m app mapping."""
    # 1) FDX v2.0 datagram roundtrip framing (Status + DataExchange bundled in one reply)
    import struct
    cmd_status = struct.pack("<HHBBBBq", 16, 0x0004, 3, 0, 0, 0, 123456)
    payload = struct.pack("<iiiiii", 0x772, 0x77A, 1, 0, 55, 0)
    cmd_ex = struct.pack("<HHHH", 8 + len(payload), 0x0005, 10, len(payload)) + payload
    dgram = FdxClient._pack_datagram([cmd_status, cmd_ex])
    parsed = FdxClient._parse_datagram(dgram)
    assert len(parsed) == 2
    assert parsed[0][0] == 0x0004 and parsed[0][1][0] == 3
    assert parsed[1][0] == 0x0005 and struct.unpack_from("<iiiiii", parsed[1][1], 4) == (0x772, 0x77A, 1, 0, 55, 0)

    # 2) Runner file generation on a copied mini project preserves original .cfg/.tse bytes 100%
    proj = tmp_path / "fbl_proj"
    (proj / "Tse" / "xml").mkdir(parents=True)
    orig_cfg = proj / "FBL_test_ver100_v16.cfg"
    orig_tse = proj / "Tse" / "Test Environment_ver90.tse"
    orig_cfg_bytes = (
        b'<VFileName V9 QL> 1 "Tse\\Test Environment_ver90.tse" \r\n'
        b'VHILInterfaceMgrAnlyz 2 Begin_Of_Object\r\n5\r\n0\r\n0\r\n2809\r\n0\r\n3030\r\n1\r\n'
        b'End_Of_Object VHILInterfaceMgrAnlyz 2\r\n'
    )
    orig_tse_bytes = (
        b'<VFileName V7 QL> 1 "xml\\FBLtest.xml" \r\n'
        b'D:\\x\\Tse\\xml\\FBLtest.xml\r\n'
        b'< 0 0 Flash Test\r\n< 1 1 \xe6\xad\xa3\xe5\x90\x91\xe5\x88\xb7\xe5\x86\x99\r\n>\r\n>\r\n'
        b'End_Of_Testcase_Exec_Flags\r\nVariant:\r\n<VFileName V7 BQL> 1 base=cfg "..\\" \r\n'
        b'< 0 0 Flash Test\r\n< 1 1 \xe6\xad\xa3\xe5\x90\x91\xe5\x88\xb7\xe5\x86\x99\r\n>\r\n>\r\n'
        b'End_Of_Testcase_Exec_Flags_W\r\nVariant:\r\n'
    )
    orig_cfg.write_bytes(orig_cfg_bytes)
    orig_tse.write_bytes(orig_tse_bytes)

    art = prepare_fdx_runner_files(str(orig_cfg), fdx_port=2899)
    assert orig_cfg.read_bytes() == orig_cfg_bytes
    assert orig_tse.read_bytes() == orig_tse_bytes
    assert art.runner_cfg.is_file() and art.fdx_xml.is_file() and art.runner_tse.is_file() and art.runner_test_xml.is_file()
    cfg_txt = art.runner_cfg.read_text(encoding="utf-8")
    assert "2899" in cfg_txt and "_FBL_AutoTool_FDX.xml" in cfg_txt and "_FBL_AutoTool_Env.tse" in cfg_txt
    tse_txt = art.runner_tse.read_text(encoding="utf-8")
    assert "< 0 0 Flash Test" not in tse_txt and "End_Of_Testcase_Exec_Flags" in tse_txt and "End_Of_Testcase_Exec_Flags_W" in tse_txt and "Variant:" in tse_txt
    test_xml_txt = art.runner_test_xml.read_text(encoding="utf-8")
    assert "Case_NormalFlash" in test_xml_txt and "Case_FlashInFactory" not in test_xml_txt
    art.cleanup()
    assert not art.runner_cfg.exists() and not art.fdx_xml.exists()

    # 3) Channel mapping sync targets isolated app_name='FBL_AutoTool' (NEVER modifies user's 'CANoe' app)
    drv = CanoeFblDriver(fdx_port=2899)
    with patch.object(
        canoe_fbl_driver, "get_channel_hw_info",
        return_value={"channel_index": 10, "name": "VN5620 Channel 6", "hw_type": 66, "hw_index": 0, "hw_channel": 5},
    ), patch.object(canoe_fbl_driver, "sync_vector_appl_config", return_value=(True, "OK")) as mock_sync:
        ok, hw_tuple, _ = drv.sync_channel_mapping(10)
        assert ok is True and hw_tuple == (66, 0, 5)
        mock_sync.assert_called_once_with(
            app_name=CANOE_FBL_APP_NAME, app_channel=0, hw_type=66, hw_index=0, hw_channel=5
        )

    # 4) Switching channels (e.g. ZCUR VN5620 Ch6 -> ZCUL VN1640 Ch4) hot-swaps WITHOUT restarting CANoe
    drv._active_channel_hw = (66, 0, 5)
    drv._active_base_cfg = str(orig_cfg.resolve())
    with patch.object(drv.fdx, "get_measurement_state", return_value=1), \
         patch.object(
             canoe_fbl_driver, "get_channel_hw_info",
             return_value={"channel_index": 3, "name": "VN1640A Channel 4", "hw_type": 59, "hw_index": 0, "hw_channel": 3},
         ), \
         patch.object(canoe_fbl_driver, "sync_vector_appl_config", return_value=(True, "OK")) as mock_swap, \
         patch.object(drv, "shutdown_managed_instance") as mock_shutdown, \
         patch.object(canoe_fbl_driver.subprocess, "Popen") as mock_popen:
        st = drv.ensure_fbl_instance(cfg_path=str(orig_cfg), vector_channel=3, auto_sync_channel=True)
        assert st["connected"] is True
        assert drv._active_channel_hw == (59, 0, 3)
        mock_swap.assert_called_once_with(
            app_name=CANOE_FBL_APP_NAME, app_channel=0, hw_type=59, hw_index=0, hw_channel=3
        )
        mock_shutdown.assert_not_called()
        mock_popen.assert_not_called()
