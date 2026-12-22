"""GAC ZCU .bin header parser & three-layer anti-mistake validation.

Verified binary layouts on real AY5T ZCUP / ZCUD release packages:
1. FlashDriver .bin (73 bytes = 9B header + 64B payload):
   - [0]      : segment count (0x01)
   - [1..4]   : big-endian download start address (0xB040FFC0)
   - [5..8]   : big-endian payload length (0x00000040 = 64)
   - [9..10]  : ASCII target magic: 'RP' (ZCUP/ZCUR) or 'LD' (ZCUD/ZCUL)
   - [25..28] : little-endian target APP start address (e.g. 0xA0000000 or 0xA004C000)
   - [29..32] : little-endian target APP length (e.g. 0x00400000 or 0x003B0000)
2. Application .bin (41B GAC header v2.4 + payload):
   - [0..2]   : header meta (01 00 01, DCID=1)
   - [3..7]   : ASCII software version (e.g. 'S.F00')
   - [8..21]  : 14-byte ASCII PartNumber ('8047005CVN0400' ZCUP / '8047004CVN0400' ZCUD)
   - [28..31] : big-endian CRC32
   - [32]     : segment count (0x01)
   - [33..36] : big-endian start address (0xA0000000 dev / 0xA004C000 release)
   - [37..40] : big-endian payload length (0x00400000 dev / 0x003B0000 release)
"""
from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from typing import List, Optional

try:
    from .config_store import ZCU_PROFILES, evaluate_f195_version_date, is_crossing_1113
except ImportError:
    from config_store import ZCU_PROFILES, evaluate_f195_version_date, is_crossing_1113


_EMBEDDED_F195_RE = re.compile(rb"AY5[_\-]PT\d[\-_][A-Za-z0-9_\-]{2,20}\d{6}[A-Za-z]?")


@dataclass
class BinFileInfo:
    role: str  # "flash_driver" | "app"
    path: str
    file_name: str
    file_size: int
    exists: bool
    detected_zcu_by_name: Optional[str] = None
    detected_zcu_by_header: Optional[str] = None
    header_magic: str = ""
    part_number: str = ""
    sw_version: str = ""
    supplier_sw_version: str = ""
    start_addr: Optional[int] = None
    data_length: Optional[int] = None
    crc32: Optional[int] = None
    driver_target_app_addr: Optional[int] = None
    driver_target_app_len: Optional[int] = None
    is_dev_name: bool = False
    is_dev_binary: Optional[bool] = None
    parse_error: str = ""

    @property
    def effective_zcu(self) -> Optional[str]:
        return self.detected_zcu_by_header or self.detected_zcu_by_name

    @property
    def is_dev_package(self) -> bool:
        if self.is_dev_binary is not None:
            return self.is_dev_binary and self.is_dev_name
        return self.is_dev_name


@dataclass
class TargetInferenceResult:
    inferred_zcu: Optional[str]  # "ZCUD" | "ZCUP" | None
    drv_zcu: Optional[str] = None
    app_zcu: Optional[str] = None
    conflict: bool = False
    conflict_message: str = ""


@dataclass
class ValidationResult:
    ok_to_proceed: bool
    hard_errors: List[str] = field(default_factory=list)
    soft_warnings: List[str] = field(default_factory=list)
    infos: List[str] = field(default_factory=list)
    flash_driver_info: Optional[BinFileInfo] = None
    app_info: Optional[BinFileInfo] = None


def _detect_zcu_from_filename(name: str) -> Optional[str]:
    low = name.lower()
    has_p = "_zcup" in low or "zcur" in low
    has_d = "_zcud" in low or "zcul" in low
    if has_p and not has_d:
        return "ZCUP"
    if has_d and not has_p:
        return "ZCUD"
    return None


def _clean_ascii(raw: bytes) -> str:
    return "".join(chr(b) for b in raw if 32 <= b < 127).strip()


def parse_flash_driver_bin(path: str) -> BinFileInfo:
    file_name = os.path.basename(path) if path else ""
    if not path or not os.path.isfile(path):
        return BinFileInfo(
            role="flash_driver",
            path=path or "",
            file_name=file_name,
            file_size=0,
            exists=False,
            parse_error="FlashDriver 文件不存在",
        )

    size = os.path.getsize(path)
    info = BinFileInfo(
        role="flash_driver",
        path=path,
        file_name=file_name,
        file_size=size,
        exists=True,
        detected_zcu_by_name=_detect_zcu_from_filename(file_name),
        is_dev_name="_dev_" in file_name.lower(),
    )

    try:
        with open(path, "rb") as f:
            head = f.read(64)
        if len(head) < 16:
            info.parse_error = f"FlashDriver 文件过小 ({size} B)"
            return info

        seg_cnt = head[0]
        addr, length = struct.unpack_from(">II", head, 1)
        if seg_cnt == 1 and length == size - 9:
            info.start_addr = addr
            info.data_length = length
            magic = _clean_ascii(head[9:11])
            info.header_magic = magic
            if magic == "RP":
                info.detected_zcu_by_header = "ZCUP"
            elif magic == "LD":
                info.detected_zcu_by_header = "ZCUD"
            if len(head) >= 33:
                t_addr, t_len = struct.unpack_from("<II", head, 25)
                if 0x80000000 <= t_addr <= 0xC0000000 and 0 < t_len <= 0x02000000:
                    info.driver_target_app_addr = t_addr
                    info.driver_target_app_len = t_len
                    # Dev FlashDriver covers full 0xA0000000/4MB range; non-dev starts at 0xA004C000
                    info.is_dev_binary = (t_addr == 0xA0000000)
        else:
            info.parse_error = "非标准 GAC FlashDriver 头部格式"
    except Exception as exc:
        info.parse_error = f"解析失败: {exc}"
    return info


def parse_app_bin(path: str) -> BinFileInfo:
    file_name = os.path.basename(path) if path else ""
    if not path or not os.path.isfile(path):
        return BinFileInfo(
            role="app",
            path=path or "",
            file_name=file_name,
            file_size=0,
            exists=False,
            parse_error="Application 文件不存在",
        )

    size = os.path.getsize(path)
    info = BinFileInfo(
        role="app",
        path=path,
        file_name=file_name,
        file_size=size,
        exists=True,
        detected_zcu_by_name=_detect_zcu_from_filename(file_name),
        is_dev_name="_dev_" in file_name.lower() or "dev_" in file_name.lower(),
    )

    try:
        with open(path, "rb") as f:
            raw = f.read()
        head = raw[:64]
        if len(head) < 41:
            info.parse_error = f"Application 文件过小 ({size} B)"
            return info

        info.sw_version = _clean_ascii(head[3:8])
        info.part_number = _clean_ascii(head[8:22])
        info.crc32 = struct.unpack_from(">I", head, 28)[0]
        seg_cnt = head[32]
        addr, length = struct.unpack_from(">II", head, 33)
        if seg_cnt >= 1 and addr >= 0x80000000 and length > 0:
            info.start_addr = addr
            info.data_length = length
            info.is_dev_binary = (addr == 0xA0000000)

        if info.part_number.startswith("8047005"):
            info.detected_zcu_by_header = "ZCUP"
        elif info.part_number.startswith("8047004"):
            info.detected_zcu_by_header = "ZCUD"

        # Extract embedded supplier SW version (DID 0xF195, e.g. AY5_PT1-2_03_261127R)
        m = _EMBEDDED_F195_RE.search(raw)
        if m:
            info.supplier_sw_version = m.group().decode("ascii", errors="ignore")
    except Exception as exc:
        info.parse_error = f"解析失败: {exc}"
    return info


def infer_zcu_from_files(flash_driver_path: str, app_path: str) -> TargetInferenceResult:
    """Infers target ZCU ('ZCUD' or 'ZCUP') from selected files and detects left/right mix-up."""
    drv_info = parse_flash_driver_bin(flash_driver_path) if flash_driver_path else None
    app_info = parse_app_bin(app_path) if app_path else None
    drv_zcu = drv_info.effective_zcu if (drv_info and drv_info.exists) else None
    app_zcu = app_info.effective_zcu if (app_info and app_info.exists) else None

    if drv_zcu and app_zcu and drv_zcu != app_zcu:
        drv_side = "左域 ZCUD" if drv_zcu == "ZCUD" else "右域 ZCUP"
        app_side = "左域 ZCUD" if app_zcu == "ZCUD" else "右域 ZCUP"
        return TargetInferenceResult(
            inferred_zcu=None,
            drv_zcu=drv_zcu,
            app_zcu=app_zcu,
            conflict=True,
            conflict_message=(
                f"【左右域混选提醒】FlashDriver ({drv_info.file_name}) 属于 {drv_side}，"
                f"但 Application ({app_info.file_name}) 属于 {app_side}！请核对并更换为同侧文件。"
            ),
        )
    return TargetInferenceResult(
        inferred_zcu=app_zcu or drv_zcu,
        drv_zcu=drv_zcu,
        app_zcu=app_zcu,
        conflict=False,
    )


def check_cross_1113_dev_requirement(
    ecu_f195: str,
    drv_info: Optional[BinFileInfo],
    app_info: Optional[BinFileInfo],
) -> Optional[str]:
    """Returns a warning string if crossing 2026-11-13 in EITHER direction without dev bin files."""
    if not app_info or not app_info.exists:
        return None
    cur_dec = evaluate_f195_version_date(ecu_f195)
    # Prefer embedded F195 inside Application binary; fallback to file path / parent folder date
    tgt_source = app_info.supplier_sw_version or app_info.path
    tgt_dec = evaluate_f195_version_date(tgt_source)

    if not is_crossing_1113(cur_dec.parsed_yymmdd, tgt_dec.parsed_yymmdd):
        return None

    non_dev_items: List[str] = []
    if drv_info and drv_info.exists and not drv_info.is_dev_package:
        non_dev_items.append(f"FlashDriver '{drv_info.file_name}'")
    if not app_info.is_dev_package:
        non_dev_items.append(f"Application '{app_info.file_name}'")

    if not non_dev_items:
        return None

    direction = "升级" if (cur_dec.parsed_yymmdd or 0) < (tgt_dec.parsed_yymmdd or 0) else "降级/回退"
    return (
        f"检测到本次{direction}跨越了 2026-11-13 版本分界线：\n"
        f"  • 当前 ECU 版本：{ecu_f195}（{cur_dec.parsed_date_str}）\n"
        f"  • 目标刷写版本：{app_info.supplier_sw_version or app_info.file_name}（{tgt_dec.parsed_date_str}）\n\n"
        f"跨 11.13 版本（无论 10.29→11.27 还是 11.27→10.29）必须使用带 dev 关键字的刷写包！\n"
        f"当前检测到非 dev 文件：{', '.join(non_dev_items)}。\n\n"
        "建议点击【否】中止并更换为带 dev 的 FlashDriver 与 Application 文件；如确认强制继续请点【是】。"
    )


def validate_flash_files(
    *,
    zcu_type: str,
    flash_driver_path: str,
    app_path: str,
    security_dll_path: str,
    canoe_cfg_path: str = "",
) -> ValidationResult:
    """Performs L1 hard-block anti-brick checks and L2 soft whitelist warnings."""
    zcu = zcu_type.upper()
    if zcu not in ZCU_PROFILES:
        return ValidationResult(ok_to_proceed=False, hard_errors=[f"未知 ZCU 类型: {zcu_type}"])

    prof = ZCU_PROFILES[zcu]
    opposite_zcu = "ZCUD" if zcu == "ZCUP" else "ZCUP"
    opp_suffix = prof["opposite_suffix"]

    drv_info = parse_flash_driver_bin(flash_driver_path)
    app_info = parse_app_bin(app_path)
    res = ValidationResult(
        ok_to_proceed=True,
        flash_driver_info=drv_info,
        app_info=app_info,
    )

    if canoe_cfg_path and not os.path.isfile(canoe_cfg_path):
        res.hard_errors.append(f"CANoe 工程文件不存在: {canoe_cfg_path}")
    if not security_dll_path or not os.path.isfile(security_dll_path):
        res.hard_errors.append(f"安全算法 DLL 文件不存在: {security_dll_path or '(未选择)'}")
    if not drv_info.exists:
        res.hard_errors.append(f"FlashDriver 文件不存在: {flash_driver_path or '(未选择)'}")
    if not app_info.exists:
        res.hard_errors.append(f"Application 文件不存在: {app_path or '(未选择)'}")

    if res.hard_errors:
        res.ok_to_proceed = False
        return res

    # L1-0: Left vs Right cross-mix between FlashDriver and Application
    if drv_info.effective_zcu and app_info.effective_zcu and drv_info.effective_zcu != app_info.effective_zcu:
        drv_side = "左域 ZCUD" if drv_info.effective_zcu == "ZCUD" else "右域 ZCUP"
        app_side = "左域 ZCUD" if app_info.effective_zcu == "ZCUD" else "右域 ZCUP"
        res.hard_errors.append(
            f"【左右域混选阻断】FlashDriver ({drv_info.file_name}) 属于 {drv_side}，"
            f"但 Application ({app_info.file_name}) 属于 {app_side}！两个文件必须同属左域或同属右域。"
        )

    # L1: Cross-ZCU mismatch (filename suffix + binary header)
    if opp_suffix in drv_info.file_name.lower() or drv_info.detected_zcu_by_name == opposite_zcu:
        res.hard_errors.append(
            f"【高危防错阻断】当前目标为 {zcu}，但 FlashDriver 文件 '{drv_info.file_name}' 属于 {opposite_zcu}！"
            "强行刷写将导致控制器死机，已禁止执行。"
        )
    if opp_suffix in app_info.file_name.lower() or app_info.detected_zcu_by_name == opposite_zcu:
        res.hard_errors.append(
            f"【高危防错阻断】当前目标为 {zcu}，但 Application 文件 '{app_info.file_name}' 属于 {opposite_zcu}！"
            "强行刷写将导致控制器死机，已禁止执行。"
        )
    if drv_info.detected_zcu_by_header and drv_info.detected_zcu_by_header != zcu:
        res.hard_errors.append(
            f"【二进制头防错阻断】当前目标为 {zcu}，但 FlashDriver 内部标识为 '{drv_info.header_magic}'"
            f"（属于 {drv_info.detected_zcu_by_header}），已禁止执行！"
        )
    if app_info.detected_zcu_by_header and app_info.detected_zcu_by_header != zcu:
        res.hard_errors.append(
            f"【二进制头防错阻断】当前目标为 {zcu}，但 Application 内部零件号为 '{app_info.part_number}'"
            f"（属于 {app_info.detected_zcu_by_header}，期望前缀 {prof['part_number_prefix']}），已禁止执行！"
        )
    if drv_info.file_size > 100_000:
        res.hard_errors.append(
            f"FlashDriver 文件体积异常大（{drv_info.file_size:,} B），疑似误选了 Application 文件，请核对！"
        )
    if app_info.file_size < 10_000:
        res.hard_errors.append(
            f"Application 文件体积异常小（{app_info.file_size:,} B），疑似误选了 FlashDriver 文件，请核对！"
        )

    if res.hard_errors:
        res.ok_to_proceed = False
        return res

    # L2: Soft whitelist & pairing warnings (user popup confirmation)
    drv_whitelist = prof["flashdrv_whitelist"]
    app_whitelist = prof["app_whitelist"]

    if drv_info.file_name not in drv_whitelist:
        res.soft_warnings.append(
            f"FlashDriver 文件名 '{drv_info.file_name}' 不在 {zcu} 标准清单 "
            f"({', '.join(drv_whitelist)}) 中，请确认是否确实要刷写此文件！"
        )
    if app_info.file_name not in app_whitelist:
        res.soft_warnings.append(
            f"Application 文件名 '{app_info.file_name}' 不在 {zcu} 标准清单 "
            f"({', '.join(app_whitelist)}) 中，请确认是否确实要刷写此文件！"
        )
    if (
        drv_info.driver_target_app_addr is not None
        and app_info.start_addr is not None
        and drv_info.driver_target_app_addr != app_info.start_addr
    ):
        res.soft_warnings.append(
            f"FlashDriver 与 Application 地址区间疑似不配对（常见于 dev 与非 dev 混用）："
            f"FlashDriver 目标区间 0x{drv_info.driver_target_app_addr:08X} / 0x{drv_info.driver_target_app_len or 0:X}，"
            f"而 Application 起始地址为 0x{app_info.start_addr:08X} / 0x{app_info.data_length or 0:X}！"
        )

    if drv_info.parse_error:
        res.soft_warnings.append(f"FlashDriver 二进制头解析提示: {drv_info.parse_error}")
    if app_info.parse_error:
        res.soft_warnings.append(f"Application 二进制头解析提示: {app_info.parse_error}")

    f195_note = f", F195={app_info.supplier_sw_version}" if app_info.supplier_sw_version else ""
    res.infos.append(
        f"目标 {zcu} (Req=0x{prof['request_id']:03X}, Resp=0x{prof['response_id']:03X}) | "
        f"App 零件号={app_info.part_number or '未知'}, 版本={app_info.sw_version or '未知'}{f195_note}, "
        f"CRC32={f'0x{app_info.crc32:08X}' if app_info.crc32 is not None else '未知'}"
    )
    return res
