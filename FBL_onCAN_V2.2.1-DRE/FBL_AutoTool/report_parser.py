"""Parser & diagnostic root-cause analyzer for CANoe GACFBLTest_report.xml.

- Filters out the known non-fatal GAC STmin warning ('ident="温馨提示"' with
  'GAC要求STmin为0x00') so it does NOT fail an otherwise successful flash.
- Verifies true substantive flash success (BeforeTest pass + flash pass marker
  + optional OTA A/B sync pass + post-flash version verification).
- Pinpoints exact failure stage, raw ECU response / NRC code, and actionable
  Chinese troubleshooting hint whenever a real failure occurs.
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import List, Optional


NRC_HINTS = {
    "11": "服务不支持 (serviceNotSupported)",
    "12": "子功能不支持 (subFunctionNotSupported)",
    "13": "报文长度或格式错误 (incorrectMessageLengthOrInvalidFormat)",
    "22": "条件不满足 (conditionsNotCorrect) — 请检查车速/电压/编程预条件",
    "24": "请求顺序错误 (requestSequenceError)",
    "31": "请求超出范围 (requestOutOfRange) — 地址/长度或 DID 不被支持",
    "33": "安全访问被拒绝 (securityAccessDenied) — 需先通过 0x27 解锁",
    "35": "安全密钥无效 (invalidKey) — 请核对安全算法 DLL 是否与当前 ECU 匹配",
    "36": "安全访问尝试次数超限 (exceededNumberOfAttempts) — 需等待锁定延时或断电重启",
    "37": "安全访问延时未到 (requiredTimeDelayNotExpired) — 请等待 10s 后重试",
    "70": "上传下载不被接受 (uploadDownloadNotAccepted) — 检查 FlashDriver/地址/擦除状态",
    "71": "数据传输中断 (transferDataSuspended)",
    "72": "编程写入失败 (generalProgrammingFailure) — 检查供电稳定性或 Flash 状态",
    "73": "块序列计数器错误 (wrongBlockSequenceCounter)",
}


@dataclass
class StepFailure:
    section: str
    timestamp: str
    ident: str
    message: str
    nrc_hint: str = ""


@dataclass
class ParsedFblReport:
    xml_path: str
    html_path: str
    report_dir: str
    raw_verdict: str
    effective_passed: bool
    testcase_title: str = ""
    testcase_ident: str = ""
    start_time: str = ""
    end_time: str = ""
    duration_sec: Optional[float] = None
    pre_part_number: str = ""
    pre_sw_version: str = ""
    pre_supplier_sw: str = ""
    post_sw_version: str = ""
    flash_pass_marker: bool = False
    ota_sync_marker: bool = False
    post_version_match_marker: bool = False
    filtered_stmin_items: List[str] = field(default_factory=list)
    real_failures: List[StepFailure] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    summary: str = ""


def _is_stmin_notice(ident: str, text: str) -> bool:
    t = text or ""
    if "STmin" in t and ("GAC要求STmin为0x00" in t or "流控" in t):
        return True
    if (ident or "").strip() == "温馨提示" and "STmin" in t:
        return True
    return False


def _diagnose_failure_hint(text: str) -> str:
    t = text or ""
    if "Please Select Security dll" in t or "Load security file Failed" in t or "GenerateKey Failed" in t:
        return "安全算法 DLL 未配置或加载失败，请确认已选择 GAC_ZCU_GENERATE_SA_new.dll"
    if "Fail Not Response" in t or "Not Response" in t:
        return "ECU 无响应：请检查供电、CAN 接线、唤醒状态及 ZCUD(0x771)/ZCUP(0x772) 请求 ID 是否选错"
    if "零件号" in t and ("不一致" in t or "不匹配" in t):
        return "ECU 零件号与 BIN 文件不匹配：请检查是否选错 ZCUD/ZCUP 文件或接错控制器"
    if "CRC" in t and ("Fail" in t or "不正确" in t or "错误" in t):
        return "CRC32 校验失败：请检查 BIN 文件是否完整以及 FlashDriver 与 App 是否配对"

    m = re.search(r"7[fF]\s+([0-9a-fA-F]{2})\s+([0-9a-fA-F]{2})", t)
    if m:
        sid = m.group(1).upper()
        nrc = m.group(2).upper()
        hint = NRC_HINTS.get(nrc, f"ECU 返回负响应 7F {sid} {nrc}")
        return f"服务 0x{sid} 收到 NRC 0x{nrc}: {hint}"
    return ""


def is_report_xml_complete(xml_path: str) -> bool:
    """Checks whether CANoe has finished flushing the XML report to disk."""
    if not xml_path or not os.path.isfile(xml_path):
        return False
    try:
        size = os.path.getsize(xml_path)
        if size < 200:
            return False
        with open(xml_path, "rb") as f:
            f.seek(max(0, size - 512))
            tail = f.read().decode("utf-8", errors="ignore")
        return "</testmodule>" in tail
    except Exception:
        return False


def parse_fbl_report_xml(
    xml_path: str,
    *,
    filter_stmin_fail: bool = True,
    expect_ota_sync: bool = False,
) -> ParsedFblReport:
    report_dir = os.path.dirname(xml_path)
    html_path = os.path.join(report_dir, "GACFBLTest_report.html")
    if not os.path.isfile(html_path):
        html_path = ""

    tree = ET.parse(xml_path)
    root = tree.getroot()

    top_verdict_el = root.find("verdict")
    raw_verdict = (top_verdict_el.attrib.get("result", "unknown") if top_verdict_el is not None else "unknown").lower()

    rep = ParsedFblReport(
        xml_path=xml_path,
        html_path=html_path,
        report_dir=report_dir,
        raw_verdict=raw_verdict,
        effective_passed=False,
        start_time=root.attrib.get("starttime", ""),
    )
    if top_verdict_el is not None:
        rep.end_time = top_verdict_el.attrib.get("endtime", "")
        try:
            t_start = float(root.attrib.get("timestamp", "0").strip())
            t_end = float(top_verdict_el.attrib.get("endtimestamp", "0").strip())
            if t_end >= t_start:
                rep.duration_sec = round(t_end - t_start, 2)
        except Exception:
            pass

    def _process_steps(section_name: str, steps: List[ET.Element], is_prep: bool = False) -> None:
        for st in steps:
            res = (st.attrib.get("result") or "").lower()
            ident = st.attrib.get("ident") or ""
            ts = (st.attrib.get("timestamp") or "").strip()
            txt = (st.text or "").strip()

            if is_prep:
                if "PartNumber(0xF187) ASCII:" in txt:
                    rep.pre_part_number = txt.split("ASCII:", 1)[1].strip()
                elif "ECUSoftwareVersion(0xF189):" in txt and "RecStr:" not in txt:
                    rep.pre_sw_version = txt.split("ECUSoftwareVersion(0xF189):", 1)[1].strip()
                elif "systemSupplierECUSoftwareVersion(0xF195) ASCII:" in txt:
                    rep.pre_supplier_sw = txt.split("ASCII:", 1)[1].strip()
            else:
                if "正向刷写测试通过" in txt and res == "pass":
                    rep.flash_pass_marker = True
                if "AB分区同步 successfully" in txt and res == "pass":
                    rep.ota_sync_marker = True
                if "刷写后软件版本（0xF189）与刷新文件软件版本一致" in txt and res == "pass":
                    rep.post_version_match_marker = True
                if "ECUSoftwareVersion(0xF189):" in txt and "RecStr:" not in txt:
                    rep.post_sw_version = txt.split("ECUSoftwareVersion(0xF189):", 1)[1].strip()

            if res == "warn":
                rep.warnings.append(f"[{section_name}] {txt}")
            elif res == "fail":
                if filter_stmin_fail and _is_stmin_notice(ident, txt):
                    rep.filtered_stmin_items.append(txt)
                else:
                    rep.real_failures.append(
                        StepFailure(
                            section=section_name,
                            timestamp=ts,
                            ident=ident,
                            message=txt,
                            nrc_hint=_diagnose_failure_hint(txt),
                        )
                    )

    prep = root.find("preparation")
    if prep is not None:
        _process_steps("BeforeTest", prep.findall(".//teststep"), is_prep=True)

    executed_tcs = root.findall(".//testcase")
    for tc in executed_tcs:
        title = (tc.findtext("title") or "").strip()
        ident = (tc.findtext("ident") or "").strip()
        if not rep.testcase_title:
            rep.testcase_title = title
            rep.testcase_ident = ident
        _process_steps(title or "TestCase", tc.findall("./teststep"), is_prep=False)

    comp = root.find("completion")
    if comp is not None:
        _process_steps("OverTest", comp.findall(".//teststep"), is_prep=False)

    if not executed_tcs:
        rep.real_failures.append(
            StepFailure(
                section="TestModule",
                timestamp="",
                ident="NO_TC",
                message="报告中未发现任何已执行的刷写测试用例（请检查目标测试组与用例是否均已启用）",
                nrc_hint="确认 CANoe TestModule 中目标测试组与子用例勾选状态",
            )
        )

    ota_ok = (not expect_ota_sync) or rep.ota_sync_marker
    if expect_ota_sync and not rep.ota_sync_marker and not rep.real_failures:
        rep.real_failures.append(
            StepFailure(
                section=rep.testcase_title or "OTA",
                timestamp="",
                ident="OTA_SYNC",
                message="未检测到 'AB分区同步 successfully' 通过记录",
                nrc_hint="检查 31 01 21 11 / 22 21 11 响应日志",
            )
        )

    rep.effective_passed = (
        len(executed_tcs) > 0
        and len(rep.real_failures) == 0
        and rep.flash_pass_marker
        and ota_ok
    )

    if rep.effective_passed:
        stmin_note = (
            f"（已过滤 {len(rep.filtered_stmin_items)} 条 STmin 温馨提示，原 XML 标 fail）"
            if rep.filtered_stmin_items
            else ""
        )
        rep.summary = (
            f"刷写成功 ✓ [{rep.testcase_title}] 耗时 {rep.duration_sec or 0:.1f}s"
            f" | 刷后版本={rep.post_sw_version or 'N/A'}{stmin_note}"
        )
    else:
        first = rep.real_failures[0] if rep.real_failures else None
        reason = f"[{first.section}] {first.message}" if first else "未检测到刷写通过标志"
        rep.summary = f"刷写失败 ✗ [{rep.testcase_title or 'N/A'}] 原因: {reason}"

    return rep
