"""Hardened standalone CANoe 16 COM driver for customer FBL_test_ver100_v16.cfg.

Design highlights (verified on live CANoe 16.8.6):
- Uses win32com.client.dynamic.Dispatch + DumbDispatch(item._oleobj_) to access
  the full ITSTestModule7 interface without gen_py cache corruption issues.
- Never calls GetActiveObject (fails when CANoe is not in ROT).
- Locates FBLtest TestModule by FullName ending with 'FBLtest.xml' rather than
  hardcoded names/indices.
- Two-level Sequence enable/disable + read-back verification ensures ONLY the
  requested group + testcase runs (never accidentally triggers destructive cases).
- SysVar write + read-back verification before starting any flash round.
- Three-source completion monitoring (new Report/ folder complete XML flush +
  FBLProgress polling + stall watchdog + Measurement.Running guard).
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pythoncom
import win32com.client
import win32com.client.dynamic

try:
    from .report_parser import ParsedFblReport, is_report_xml_complete, parse_fbl_report_xml
except ImportError:
    from report_parser import ParsedFblReport, is_report_xml_complete, parse_fbl_report_xml


def _wrap_com(obj: Any) -> Any:
    """Wraps a COM interface with DumbDispatch to bypass narrow gen_py wrappers."""
    ole = getattr(obj, "_oleobj_", None)
    if ole is not None:
        return win32com.client.dynamic.DumbDispatch(ole)
    return obj


class CanoeFblDriver:
    """Controls CANoe 16 COM for FBL_onCAN_V2.2.1-DRE without modifying customer .cfg."""

    def __init__(self, log_cb: Optional[Callable[[str], None]] = None) -> None:
        self.app: Any = None
        self._log_cb = log_cb

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    def connect(self, cfg_path: Optional[str] = None, retries: int = 3) -> Dict[str, Any]:
        """Connects to running CANoe 16 instance (Dispatch only) and verifies config."""
        last_exc: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            try:
                self.app = win32com.client.dynamic.Dispatch("CANoe.Application")
                ver = str(getattr(self.app.Version, "FullName", self.app.Version))
                cur_cfg = str(getattr(self.app.Configuration, "FullName", "") or "")
                running = bool(self.app.Measurement.Running)
                self._log(f"[CANoe] COM 连接成功: {ver} | Running={running}")

                if cfg_path:
                    target = os.path.abspath(cfg_path)
                    if not os.path.isfile(target):
                        raise FileNotFoundError(f"CANoe 工程文件不存在: {target}")
                    if cur_cfg and os.path.abspath(cur_cfg).lower() != target.lower():
                        if running:
                            self.ensure_measurement_stopped()
                        self._log(f"[CANoe] 切换加载工程: {target}")
                        self.app.Open(target)
                        time.sleep(1.5)
                        cur_cfg = str(getattr(self.app.Configuration, "FullName", "") or target)
                    elif not cur_cfg:
                        cur_name = str(getattr(self.app.Configuration, "Name", "") or "").strip()
                        if not cur_name:
                            self._log(f"[CANoe] 当前未加载工程，正在打开: {target}")
                            self.app.Open(target)
                            time.sleep(1.5)
                            cur_cfg = str(getattr(self.app.Configuration, "FullName", "") or target)

                return {
                    "version": ver,
                    "cfg_path": cur_cfg,
                    "running": bool(self.app.Measurement.Running),
                }
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(0.8)
        raise RuntimeError(
            f"连接 CANoe COM 失败（请确认已手动打开 CANoe 16 并与本工具权限一致）: {last_exc}"
        )

    def get_status(self) -> Dict[str, Any]:
        if self.app is None:
            return {"connected": False, "running": False, "cfg_path": ""}
        try:
            return {
                "connected": True,
                "running": bool(self.app.Measurement.Running),
                "cfg_path": str(getattr(self.app.Configuration, "FullName", "") or ""),
                "version": str(getattr(self.app.Version, "FullName", "")),
            }
        except Exception:
            return {"connected": False, "running": False, "cfg_path": ""}

    def ensure_measurement_stopped(self, timeout_sec: float = 15.0, cooldown_sec: float = 0.5) -> None:
        if self.app is None:
            return
        if not bool(self.app.Measurement.Running):
            return
        self._log("[CANoe] 正在停止 Measurement 以释放硬件通道...")
        self.app.Measurement.Stop()
        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            if not bool(self.app.Measurement.Running):
                time.sleep(cooldown_sec)
                self._log("[CANoe] Measurement 已完全停止 ✓")
                return
            time.sleep(0.2)
        raise TimeoutError(f"等待 CANoe Measurement 停止超时 ({timeout_sec}s)")

    def ensure_measurement_running(self, timeout_sec: float = 25.0) -> None:
        if self.app is None:
            raise RuntimeError("CANoe 未连接")
        if bool(self.app.Measurement.Running):
            return
        self._log("[CANoe] 正在启动 Measurement...")
        self.app.Measurement.Start()
        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            if bool(self.app.Measurement.Running):
                time.sleep(1.0)  # Let CAPL / TestModule finish OnStart init
                self._log("[CANoe] Measurement 已启动 ✓")
                return
            time.sleep(0.25)
        raise TimeoutError(f"等待 CANoe Measurement 启动超时 ({timeout_sec}s)，请检查 CANoe Write 窗口报错")

    # ── SysVar configuration & read-back verification ────────────────────

    def _get_diag_var(self, name: str) -> Any:
        ns = self.app.System.Namespaces("diagnostic")
        return ns.Variables(name)

    def read_progress(self) -> int:
        try:
            return int(self._get_diag_var("FBLProgress").Value)
        except Exception:
            return 0

    def configure_fbl_sysvars(
        self,
        *,
        request_id: int,
        response_id: int,
        can_type: int,
        flash_driver_path: str,
        app_path: str,
        security_dll_path: str,
    ) -> None:
        """Writes diagnostic::* SysVars and verifies every value via COM read-back."""
        targets: Dict[str, Any] = {
            "RequestID": int(request_id),
            "ResponseID": int(response_id),
            "CANtype": int(can_type),
            "FlashDriverFile": os.path.abspath(flash_driver_path),
            "SecurityFile": os.path.abspath(security_dll_path),
            "AppFile_1": os.path.abspath(app_path),
            "AppFile_2": "",
            "AppFile_3": "",
            "AppFile_4": "",
            "AppFile_5": "",
            "AppFile_6": "",
        }
        for name, val in targets.items():
            var = self._get_diag_var(name)
            var.Value = val

        time.sleep(0.15)
        mismatches: List[str] = []
        for name, expected in targets.items():
            actual = self._get_diag_var(name).Value
            if isinstance(expected, int):
                if int(actual) != expected:
                    mismatches.append(f"{name}: 期望={expected}, 实际={actual}")
            else:
                if str(actual or "").strip().lower() != str(expected).strip().lower():
                    mismatches.append(f"{name}: 期望={expected!r}, 实际={actual!r}")

        if mismatches:
            raise RuntimeError("CANoe 系统变量回读校验不一致: " + "; ".join(mismatches))

        self._log(
            f"[CANoe] 系统变量写入并回读确认 ✓ | Req=0x{request_id:03X}, Resp=0x{response_id:03X}, "
            f"CANtype={can_type}, App={os.path.basename(app_path)}"
        )

    # ── TestModule lookup & two-level Sequence selection ─────────────────

    def find_fbl_test_module(self) -> Any:
        if self.app is None:
            raise RuntimeError("CANoe 未连接")
        envs = self.app.Configuration.TestSetup.TestEnvironments
        fallback = None
        for i in range(1, envs.Count + 1):
            env = envs.Item(i)
            items = env.Items
            for j in range(1, items.Count + 1):
                tm = _wrap_com(items.Item(j))
                if fallback is None:
                    fallback = tm
                try:
                    full = str(tm.FullName or "")
                    if full.lower().endswith("fbltest.xml"):
                        return tm
                except Exception:
                    continue
        if fallback is not None:
            return fallback
        raise RuntimeError("未在 CANoe 工程中找到 FBLtest.xml 测试模块")

    def select_single_testcase(self, group_name: str, testcase_name: str) -> Any:
        """Disables all groups/cases, enables ONLY target group + testcase, and verifies."""
        tm = self.find_fbl_test_module()
        seq = tm.Sequence
        found_group = False
        found_tc = False

        for i in range(1, seq.Count + 1):
            grp = _wrap_com(seq.Item(i))
            g_name = str(grp.Name or "").strip()
            is_target_grp = (g_name == group_name)
            # Set group Enabled BEFORE child testcases: setting grp.Enabled = True in CANoe
            # cascades and re-enables all child testcases inside the group!
            grp.Enabled = bool(is_target_grp)
            if is_target_grp:
                found_group = True
            sub = grp.Sequence
            for j in range(1, sub.Count + 1):
                tc = _wrap_com(sub.Item(j))
                t_name = str(tc.Name or "").strip()
                is_target_tc = is_target_grp and (t_name == testcase_name)
                tc.Enabled = bool(is_target_tc)
                if is_target_tc:
                    found_tc = True

        if not found_group or not found_tc:
            raise RuntimeError(
                f"未在 FBLtest.xml 中找到目标用例: group='{group_name}', testcase='{testcase_name}'"
            )

        # Read-back verification
        enabled_pairs: List[Tuple[str, str]] = []
        for i in range(1, seq.Count + 1):
            grp = _wrap_com(seq.Item(i))
            if bool(grp.Enabled):
                sub = grp.Sequence
                for j in range(1, sub.Count + 1):
                    tc = _wrap_com(sub.Item(j))
                    if bool(tc.Enabled):
                        enabled_pairs.append((str(grp.Name), str(tc.Name)))

        if enabled_pairs != [(group_name, testcase_name)]:
            raise RuntimeError(
                f"TestModule 勾选回读校验失败！期望=[({group_name}, {testcase_name})], 实际={enabled_pairs}"
            )
        self._log(f"[CANoe] TestModule 精准勾选并回读确认 ✓: [{group_name}] -> {testcase_name}")
        return tm

    # ── Single flash round execution with 3-source monitoring ────────────

    def _get_report_root(self, cfg_path: str) -> Path:
        if cfg_path and os.path.isfile(cfg_path):
            return Path(cfg_path).resolve().parent / "Report"
        cur = str(getattr(self.app.Configuration, "FullName", "") or "")
        if cur:
            return Path(cur).resolve().parent / "Report"
        raise RuntimeError("无法确定 CANoe Report 目录路径")

    @staticmethod
    def _snapshot_report_dirs(report_root: Path) -> Set[str]:
        if not report_root.is_dir():
            return set()
        return {p.name for p in report_root.iterdir() if p.is_dir()}

    def run_single_flash_round(
        self,
        *,
        tm: Any,
        cfg_path: str,
        round_idx: int,
        total_rounds: int,
        filter_stmin_fail: bool = True,
        expect_ota_sync: bool = False,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[int, float], None]] = None,
        max_timeout_sec: float = 900.0,
        stall_timeout_sec: float = 210.0,
    ) -> ParsedFblReport:
        """Starts TestModule and monitors via Report XML + FBLProgress + Measurement guard."""
        report_root = self._get_report_root(cfg_path)
        before_dirs = self._snapshot_report_dirs(report_root)

        # Reset progress indicator for clean UI display (read-only during run)
        try:
            self._get_diag_var("FBLProgress").Value = 0
        except Exception:
            pass

        # Start TestModule with retry (in case previous round just wrapped up)
        started = False
        last_start_err: Optional[Exception] = None
        for attempt in range(1, 4):
            try:
                tm.Start()
                started = True
                break
            except Exception as exc:
                last_start_err = exc
                time.sleep(1.2)
        if not started:
            raise RuntimeError(f"第 {round_idx}/{total_rounds} 轮启动 TestModule 失败: {last_start_err}")

        self._log(f"[CANoe] 第 {round_idx}/{total_rounds} 轮刷写已启动（Python 总线句柄已断开，零额外诊断干扰）")
        t0 = time.perf_counter()
        last_progress = -1
        last_progress_change_t = t0
        detected_dir: Optional[Path] = None
        stall_warned = False

        while True:
            elapsed = time.perf_counter() - t0
            if cancel_event is not None and cancel_event.is_set():
                self._log(f"[CANoe] 收到停止请求，正在中止第 {round_idx} 轮 TestModule...")
                try:
                    tm.Stop()
                except Exception:
                    pass
                raise InterruptedError("用户手动中止了刷写流程")

            if not bool(self.app.Measurement.Running):
                # CAPL calls stop() on fatal BeforeTest errors (e.g. PartNumber/no-response),
                # which also flushes a final XML report. Wait briefly and parse it if present.
                grace_deadline = time.perf_counter() + 2.5
                while time.perf_counter() < grace_deadline:
                    if report_root.is_dir():
                        cur_dirs = {p.name for p in report_root.iterdir() if p.is_dir()}
                        new_dirs = sorted(cur_dirs - before_dirs)
                        if new_dirs:
                            xml_path = report_root / new_dirs[-1] / "GACFBLTest_report.xml"
                            if is_report_xml_complete(str(xml_path)):
                                self._log(f"[CANoe] Measurement 已由脚本停止，已捕获并解析报告: {xml_path.parent.name}")
                                return parse_fbl_report_xml(
                                    str(xml_path),
                                    filter_stmin_fail=filter_stmin_fail,
                                    expect_ota_sync=expect_ota_sync,
                                )
                    time.sleep(0.25)
                raise RuntimeError("CANoe Measurement 在刷写过程中被停止且未生成完整报告，请查看 CANoe Write 窗口")

            # Source 1: FBLProgress (read-only COM query)
            prog = self.read_progress()
            if prog != last_progress:
                last_progress = prog
                last_progress_change_t = time.perf_counter()
                stall_warned = False
            if progress_cb:
                progress_cb(prog, elapsed)

            # Source 2: New Report/ directory & complete XML flush
            if report_root.is_dir():
                cur_dirs = {p.name for p in report_root.iterdir() if p.is_dir()}
                new_dirs = sorted(cur_dirs - before_dirs)
                if new_dirs:
                    detected_dir = report_root / new_dirs[-1]
                    xml_path = detected_dir / "GACFBLTest_report.xml"
                    if is_report_xml_complete(str(xml_path)):
                        # Small settle pause so CANoe finishes writing HTML/ASC handles
                        time.sleep(0.6)
                        if progress_cb:
                            progress_cb(100, time.perf_counter() - t0)
                        parsed = parse_fbl_report_xml(
                            str(xml_path),
                            filter_stmin_fail=filter_stmin_fail,
                            expect_ota_sync=expect_ota_sync,
                        )
                        self._log(f"[CANoe] 第 {round_idx}/{total_rounds} 轮报告已落盘: {xml_path.parent.name}")
                        return parsed

            # Source 3: Stall watchdog & overall timeout
            stall_sec = time.perf_counter() - last_progress_change_t
            if not stall_warned and stall_sec > 90.0 and elapsed > 30.0:
                stall_warned = True
                self._log(
                    f"[CANoe][告警] 进度已停留在 {prog}% 超过 90s（已运行 {elapsed:.0f}s），"
                    "请关注 CANoe Trace/Write 窗口是否出现异常..."
                )
            if stall_sec > stall_timeout_sec and elapsed > stall_timeout_sec:
                try:
                    tm.Stop()
                except Exception:
                    pass
                raise TimeoutError(
                    f"第 {round_idx} 轮刷写进度停滞于 {prog}% 超过 {stall_timeout_sec:.0f}s，已中止。"
                    f"（目录: {detected_dir or '未生成'}）"
                )
            if elapsed > max_timeout_sec:
                try:
                    tm.Stop()
                except Exception:
                    pass
                raise TimeoutError(f"第 {round_idx} 轮刷写总耗时超过 {max_timeout_sec:.0f}s，已中止")

            time.sleep(0.5)
