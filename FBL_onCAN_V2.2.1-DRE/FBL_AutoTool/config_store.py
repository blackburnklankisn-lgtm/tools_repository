"""Persistent configuration store & ESK backup manager for standalone FBL_AutoTool.

All data lives under FBL_AutoTool/data/ so the whole folder is portable and
can be distributed directly to other engineers.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _resolve_dirs() -> Tuple[Path, Path]:
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        # Walk up to find FBL_test_ver100_v16.cfg if running under FBL_AutoTool/dist/ZCU_FBL_AutoTool/
        proj_dir = exe_dir.parent
        for cand in (exe_dir, exe_dir.parent, exe_dir.parent.parent, exe_dir.parent.parent.parent):
            if (cand / "FBL_test_ver100_v16.cfg").is_file():
                proj_dir = cand
                break
        # Keep data/ under FBL_AutoTool/data when running inside FBL_AutoTool/dist/ZCU_FBL_AutoTool/
        if exe_dir.parent.name.lower() == "dist" and (
            (exe_dir.parent.parent / "main.py").is_file()
            or (exe_dir.parent.parent / "start_fbl_tool.bat").is_file()
            or (exe_dir.parent.parent / "data").is_dir()
        ):
            return exe_dir.parent.parent, proj_dir
        return exe_dir, proj_dir
    pkg_dir = Path(__file__).resolve().parent
    return pkg_dir, pkg_dir.parent


PACKAGE_DIR, FBL_PROJECT_DIR = _resolve_dirs()
DATA_DIR = PACKAGE_DIR / "data"
CONFIG_FILE = DATA_DIR / "config.json"
ESK_BACKUP_DIR = DATA_DIR / "esk_backups"
LOG_DIR = DATA_DIR / "logs"

ZCU_PROFILES: Dict[str, Dict[str, Any]] = {
    "ZCUP": {
        "zcu_type": "ZCUP",
        "display_name": "ZCUP (ZCUR 右域控制器)",
        "request_id": 0x772,
        "response_id": 0x77A,
        "func_id": 0x7DF,
        "file_suffix": "_zcup",
        "opposite_suffix": "_zcud",
        "flashdrv_magic": "RP",
        "part_number_prefix": "8047005",
        "supports_esk": True,
        "flashdrv_whitelist": [
            "OTA_dev_FlashDrv_zcup.bin",
            "OTA_FlashDrv_zcup.bin",
        ],
        "app_whitelist": [
            "OTA_dev_AY5T_zcup.bin",
            "OTA_AY5T_zcup.bin",
        ],
    },
    "ZCUD": {
        "zcu_type": "ZCUD",
        "display_name": "ZCUD (ZCUL 左域控制器)",
        "request_id": 0x771,
        "response_id": 0x779,
        "func_id": 0x7DF,
        "file_suffix": "_zcud",
        "opposite_suffix": "_zcup",
        "flashdrv_magic": "LD",
        "part_number_prefix": "8047004",
        "supports_esk": False,
        "flashdrv_whitelist": [
            "OTA_dev_FlashDrv_zcud.bin",
            "OTA_FlashDrv_zcud.bin",
        ],
        "app_whitelist": [
            "OTA_dev_AY5T_zcud.bin",
            "OTA_AY5T_zcud.bin",
        ],
    },
}

BUS_TYPE_MAP: Dict[str, int] = {
    "CAN": 0,
    "CANFD": 1,
    "CANFD_DLC8": 2,
}

FLASH_MODES: Dict[str, Dict[str, Any]] = {
    "normal_x2": {
        "label": "一键连刷 2 次（正常刷写 × 2，推荐）",
        "group_name": "正向刷写",
        "testcase_name": "Case_NormalFlash",
        "rounds": 2,
        "is_ota": False,
    },
    "normal_x1": {
        "label": "单次正常刷写（正向刷写 × 1）",
        "group_name": "正向刷写",
        "testcase_name": "Case_NormalFlash",
        "rounds": 1,
        "is_ota": False,
    },
}

CROSS_1113_RECOMMENDED_MODES = frozenset({"normal_x2"})

ESK_CUTOFF_YYMMDD = 261113  # 2026-11-13 layout change cutoff


def is_recommended_cross_1113_mode(mode_key: str) -> bool:
    return mode_key in CROSS_1113_RECOMMENDED_MODES


def is_crossing_1113(
    from_yymmdd: Optional[int],
    to_yymmdd: Optional[int],
    cutoff_yymmdd: int = ESK_CUTOFF_YYMMDD,
) -> bool:
    """Returns True when upgrading OR downgrading crosses the 2026-11-13 layout boundary."""
    if from_yymmdd is None or to_yymmdd is None:
        return False
    return (from_yymmdd < cutoff_yymmdd <= to_yymmdd) or (to_yymmdd < cutoff_yymmdd <= from_yymmdd)


def default_config(project_dir: Optional[Path] = None) -> Dict[str, Any]:
    proj = Path(project_dir) if project_dir else FBL_PROJECT_DIR
    default_cfg = str(proj / "FBL_test_ver100_v16.cfg")
    default_dll = str(proj / "GAC_ZCU_GENERATE_SA_new.dll")
    return {
        "zcu_type": "ZCUP",
        "bus_type": "CANFD",  # Default CANFD as required
        "flash_mode": "normal_x2",
        "esk_policy": "force",  # "force" (always backup & write-back on ZCUP) | "skip"
        "default_vehicle_id": "ZCUP",
        "canoe_cfg_path": default_cfg if os.path.isfile(default_cfg) else "",
        "canoe_exe_path": "",
        "fdx_port": 2899,
        "vector_channel": 0,
        "auto_sync_canoe_channel": True,
        "nominal_bitrate": 500000,
        "data_bitrate": 5000000,
        "brs": True,
        "filter_stmin_fail": True,
        "last_browse_dir": str(proj),
        "slots": {
            "ZCUD": {
                "flash_driver": "",
                "app_file": "",
                "security_dll": default_dll if os.path.isfile(default_dll) else "",
            },
            "ZCUP": {
                "flash_driver": "",
                "app_file": "",
                "security_dll": default_dll if os.path.isfile(default_dll) else "",
            },
        },
    }


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class ConfigStore:
    def __init__(
        self,
        config_path: Optional[Path] = None,
        backup_dir: Optional[Path] = None,
        project_dir: Optional[Path] = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path else CONFIG_FILE
        self.backup_dir = Path(backup_dir) if backup_dir else ESK_BACKUP_DIR
        self.project_dir = Path(project_dir) if project_dir else FBL_PROJECT_DIR
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)

    def _heal_portable_paths(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Auto-relocates stale PC-specific .cfg/.dll/dir paths after folder copy."""
        local_cfg = self.project_dir / "FBL_test_ver100_v16.cfg"
        local_dll = self.project_dir / "GAC_ZCU_GENERATE_SA_new.dll"

        cfg_p = str(cfg.get("canoe_cfg_path") or "").strip()
        if (not cfg_p or not os.path.isfile(cfg_p)) and local_cfg.is_file():
            cfg["canoe_cfg_path"] = str(local_cfg)

        browse_d = str(cfg.get("last_browse_dir") or "").strip()
        if not browse_d or not os.path.isdir(browse_d):
            cfg["last_browse_dir"] = str(self.project_dir)

        slots = cfg.setdefault("slots", {})
        for zcu in ("ZCUD", "ZCUP"):
            slot = slots.setdefault(zcu, {"flash_driver": "", "app_file": "", "security_dll": ""})
            dll_p = str(slot.get("security_dll") or "").strip()
            if (not dll_p or not os.path.isfile(dll_p)) and local_dll.is_file():
                slot["security_dll"] = str(local_dll)
        return cfg

    def load(self) -> Dict[str, Any]:
        defaults = default_config(self.project_dir)
        if not self.config_path.is_file():
            return defaults
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = _deep_merge(defaults, raw)
                if merged.get("zcu_type") not in ZCU_PROFILES:
                    merged["zcu_type"] = "ZCUP"
                if merged.get("bus_type") not in BUS_TYPE_MAP:
                    merged["bus_type"] = "CANFD"
                if merged.get("flash_mode") not in FLASH_MODES:
                    merged["flash_mode"] = "normal_x2"
                if merged.get("esk_policy") not in ("force", "skip"):
                    merged["esk_policy"] = "force"
                return self._heal_portable_paths(merged)
        except Exception:
            pass
        return defaults

    def save(self, data: Dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.config_path)

    def save_esk_backup(
        self,
        *,
        zcu_type: str,
        esk_hex: str,
        vehicle_id: str = "",
        part_number: str = "",
        supplier_sw_version: str = "",
        ecu_sw_version: str = "",
        vin: str = "",
        note: str = "",
    ) -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        ts_str = time.strftime("%Y%m%d_%H%M%S")
        veh = (vehicle_id or "").strip() or zcu_type
        safe_tag = re.sub(r"[^A-Za-z0-9_-]", "", (vin or veh or "UNKNOWN"))[:20] or "UNKNOWN"
        filename = f"ESK_{zcu_type}_{safe_tag}_{ts_str}.json"
        path = self.backup_dir / filename
        cleaned = esk_hex.replace(" ", "").upper()
        normalized_hex = " ".join(cleaned[i:i + 2] for i in range(0, len(cleaned), 2))
        payload = {
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "zcu_type": zcu_type,
            "vehicle_id": veh,
            "did": "0203",
            "esk_hex": normalized_hex,
            "byte_length": len(normalized_hex.split()) if normalized_hex else 0,
            "is_blank": is_esk_blank(normalized_hex),
            "vin": vin,
            "part_number": part_number,
            "supplier_sw_version": supplier_sw_version,
            "ecu_sw_version": ecu_sw_version,
            "note": note,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def list_esk_backups(self, limit: int = 50) -> List[Dict[str, Any]]:
        if not self.backup_dir.is_dir():
            return []
        files = sorted(
            self.backup_dir.glob("ESK_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        items: List[Dict[str, Any]] = []
        for p in files[:limit]:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                data["file_path"] = str(p)
                data["file_name"] = p.name
                if not str(data.get("vehicle_id") or "").strip():
                    data["vehicle_id"] = data.get("zcu_type") or "ZCUP"
                items.append(data)
            except Exception:
                continue
        return items

    def update_esk_backup_vehicle_id(self, file_path: str, vehicle_id: str) -> str:
        """Persists a user-edited vehicle_id (车号, e.g. PVL027) back to its ESK JSON."""
        p = Path(file_path)
        if not p.is_file():
            raise FileNotFoundError(f"ESK 备份文件不存在: {file_path}")
        data = json.loads(p.read_text(encoding="utf-8"))
        new_veh = (vehicle_id or "").strip() or str(data.get("zcu_type") or "ZCUP")
        data["vehicle_id"] = new_veh
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
        return new_veh


def is_esk_blank(esk_hex: str) -> bool:
    """Returns True if ESK is empty or one of the 3 patterns rejected by ZCUR IMMO_IsEskWritten():
    - all 0x00
    - all 0xFF
    - step-0x11 ascending (00 11 22 ... FF)
    """
    cleaned = esk_hex.replace(" ", "").upper()
    if not cleaned or len(cleaned) % 2 != 0:
        return True
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError:
        return True
    if all(b == 0x00 for b in raw) or all(b == 0xFF for b in raw):
        return True
    if len(raw) == 16 and all(raw[i] == ((i * 0x11) & 0xFF) for i in range(16)):
        return True
    return False


@dataclass
class VersionDateDecision:
    raw_version: str
    parsed_yymmdd: Optional[int]
    parsed_date_str: str
    is_before_cutoff: Optional[bool]
    reason: str


def evaluate_f195_version_date(version_str: str, cutoff_yymmdd: int = ESK_CUTOFF_YYMMDD) -> VersionDateDecision:
    """Evaluates whether supplier SW version (DID 0xF195) predates 2026-11-13."""
    raw = (version_str or "").strip()
    if not raw:
        return VersionDateDecision(raw, None, "", None, "DID 0xF195 版本字符串为空，无法自动判断日期")

    m8 = re.search(r"(20\d{2})[-_./]?(0[1-9]|1[0-2])[-_./]?(0[1-9]|[12]\d|3[01])", raw)
    if m8:
        yy = int(m8.group(1)) % 100
        mm = int(m8.group(2))
        dd = int(m8.group(3))
        val = yy * 10000 + mm * 100 + dd
        dstr = f"20{yy:02d}-{mm:02d}-{dd:02d}"
        before = val < cutoff_yymmdd
        return VersionDateDecision(
            raw,
            val,
            dstr,
            before,
            f"解析日期 {dstr} {'早于' if before else '不早于'} 2026-11-13",
        )

    m6 = re.search(r"(?<!\d)(\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=[A-Za-z]|$|[^0-9])", raw)
    if m6:
        yy = int(m6.group(1))
        mm = int(m6.group(2))
        dd = int(m6.group(3))
        if 20 <= yy <= 39:
            val = yy * 10000 + mm * 100 + dd
            dstr = f"20{yy:02d}-{mm:02d}-{dd:02d}"
            before = val < cutoff_yymmdd
            return VersionDateDecision(
                raw,
                val,
                dstr,
                before,
                f"解析日期 {dstr} {'早于' if before else '不早于'} 2026-11-13",
            )

    return VersionDateDecision(raw, None, "", None, f"无法从 '{raw}' 解析日期(YYMMDD)")
