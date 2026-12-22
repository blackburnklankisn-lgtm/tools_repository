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

import ctypes
import os
import threading
import time
import winreg
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pythoncom
import win32com.client
import win32com.client.dynamic

try:
    from .report_parser import ParsedFblReport, is_report_xml_complete, parse_fbl_report_xml
    from .zcu_uds_client import get_channel_hw_info, sync_vector_appl_config
except ImportError:
    from report_parser import ParsedFblReport, is_report_xml_complete, parse_fbl_report_xml
    from zcu_uds_client import get_channel_hw_info, sync_vector_appl_config


_CANOE_PROGIDS = (
    "CANoe.Application",
    "CANoe.Application.1",
    "{7F31DEB1-5BCC-11D3-8562-00105A3E017B}",
)
_HRESULT_CLASSSTRING = -2147221005  # 0x800401F3 CO_E_CLASSSTRING
_HRESULT_CLASSNOTREG = -2147221164  # 0x80040154 REGDB_E_CLASSNOTREG


class CanoeComNotRegisteredError(RuntimeError):
    """Raised when CANoe COM server ProgID/CLSID is not registered in Windows Registry."""

    def __init__(self, message: str, register_exe: Optional[str] = None) -> None:
        super().__init__(message)
        self.register_exe = register_exe or ""


class CanoeNotRunningError(RuntimeError):
    """Raised during passive check when no CANoe process is currently running."""


class CanoeMultiInstanceConflictError(RuntimeError):
    """Raised when multiple CANoe instances are open and COM bound to a non-FBL instance."""


def _wrap_com(obj: Any) -> Any:
    """Wraps a COM interface with DumbDispatch to bypass narrow gen_py wrappers."""
    ole = getattr(obj, "_oleobj_", None)
    if ole is not None:
        return win32com.client.dynamic.DumbDispatch(ole)
    return obj


def list_running_canoe_processes() -> List[Dict[str, Any]]:
    """Read-only enumeration of running CANoe64.exe / CANoe32.exe processes via Win32 Toolhelp."""
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE:
        return []

    results: List[Dict[str, Any]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return []
        while True:
            exe_name = str(entry.szExeFile)
            if exe_name.lower() in ("canoe64.exe", "canoe32.exe"):
                full_path = ""
                hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, entry.th32ProcessID)
                if hproc:
                    try:
                        buf = ctypes.create_unicode_buffer(1024)
                        size = ctypes.c_uint32(1024)
                        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                            full_path = buf.value
                    finally:
                        kernel32.CloseHandle(hproc)
                results.append({"pid": int(entry.th32ProcessID), "name": exe_name, "exe_path": full_path})
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return results


def find_register_components_exe() -> Optional[str]:
    """Locates Vector CANoe RegisterComponents.exe from running process, env vars, or registry."""
    candidates: List[Path] = []
    for proc in list_running_canoe_processes():
        exe_p = proc.get("exe_path")
        if exe_p:
            candidates.append(Path(exe_p).parent / "RegisterComponents.exe")

    for env_key in ("CANoe_InstallDir64", "CANoe_InstallDir", "CANoe_InstallDir32"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.append(Path(val) / "RegisterComponents.exe")
            candidates.append(Path(val) / "Exec64" / "RegisterComponents.exe")

    for reg_sub in (r"SOFTWARE\Vector\CANoe", r"SOFTWARE\WOW6432Node\Vector\CANoe"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_sub) as key:
                idx = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(key, sub_name) as sk:
                            p_val, _ = winreg.QueryValueEx(sk, "Path")
                            if p_val:
                                candidates.append(Path(p_val) / "Exec64" / "RegisterComponents.exe")
                                candidates.append(Path(p_val) / "Exec32" / "RegisterComponents.exe")
                    except OSError:
                        continue
        except OSError:
            continue

    candidates.append(Path(r"C:\Program Files\Vector CANoe 16\Exec64\RegisterComponents.exe"))
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _is_com_not_registered_exc(exc: Exception) -> bool:
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int) and args[0] in (_HRESULT_CLASSSTRING, _HRESULT_CLASSNOTREG):
        return True
    txt = str(exc)
    return ("-2147221005" in txt) or ("-2147221164" in txt) or ("无效的类字符串" in txt) or ("没有注册类" in txt)


def _same_cfg_path(path_a: str, path_b: str) -> bool:
    if not path_a or not path_b:
        return False
    return os.path.normcase(os.path.abspath(path_a)) == os.path.normcase(os.path.abspath(path_b))


class CanoeFblDriver:
    """Controls CANoe 16 COM for FBL_onCAN_V2.2.1-DRE without modifying customer .cfg."""

    def __init__(self, log_cb: Optional[Callable[[str], None]] = None) -> None:
        self.app: Any = None
        self._log_cb = log_cb

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    def _dispatch_with_fallback(self) -> Tuple[Any, str]:
        not_reg_errors: List[Exception] = []
        last_exc: Optional[Exception] = None
        for prog_id in _CANOE_PROGIDS:
            try:
                app = win32com.client.dynamic.Dispatch(prog_id)
                return app, prog_id
            except Exception as exc:
                last_exc = exc
                if _is_com_not_registered_exc(exc):
                    not_reg_errors.append(exc)
                    continue
                raise
        if not_reg_errors and len(not_reg_errors) == len(_CANOE_PROGIDS):
            reg_exe = find_register_components_exe()
            hint = (
                f"请先关闭 CANoe，右键以管理员身份运行以下程序完成 COM 注册：\n{reg_exe}"
                if reg_exe
                else "请先关闭 CANoe，找到 CANoe 安装目录 Exec64\\RegisterComponents.exe 并以管理员身份运行一次。"
            )
            raise CanoeComNotRegisteredError(
                f"当前电脑的 CANoe COM 组件未在 Windows 注册表中注册 (0x800401F3)。\n{hint}",
                register_exe=reg_exe,
            )
        raise RuntimeError(str(last_exc))

    def connect(
        self,
        cfg_path: Optional[str] = None,
        retries: int = 3,
        *,
        allow_launch: bool = True,
        allow_switch_confirm_cb: Optional[Callable[[str], bool]] = None,
    ) -> Dict[str, Any]:
        """Connects to CANoe 16 with multi-instance safety & COM registration diagnostics.

        - Never silently overwrites another open CANoe project (e.g. Simulation).
        - If allow_launch=False and no CANoe process exists, raises CanoeNotRunningError
          without launching a new CANoe process.
        """
        running_procs = list_running_canoe_processes()
        if not allow_launch and not running_procs:
            raise CanoeNotRunningError("未检测到正在运行的 CANoe 16 实例，请先打开 CANoe 并加载 FBL 工程。")

        last_exc: Optional[Exception] = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                self.app, used_prog_id = self._dispatch_with_fallback()
                ver = str(getattr(self.app.Version, "FullName", self.app.Version))
                cur_cfg = str(getattr(self.app.Configuration, "FullName", "") or "")
                running = bool(self.app.Measurement.Running)
                proc_cnt = len(list_running_canoe_processes())
                self._log(
                    f"[CANoe] COM 连接成功 ({used_prog_id}): {ver} | "
                    f"工程={os.path.basename(cur_cfg) if cur_cfg else '未加载'} | Running={running} | 进程数={proc_cnt}"
                )

                if cfg_path:
                    target = os.path.abspath(cfg_path)
                    if not os.path.isfile(target):
                        raise FileNotFoundError(f"CANoe 工程文件不存在: {target}")
                    if cur_cfg and not _same_cfg_path(cur_cfg, target):
                        cur_name = os.path.basename(cur_cfg)
                        tgt_name = os.path.basename(target)
                        if proc_cnt >= 2:
                            raise CanoeMultiInstanceConflictError(
                                f"检测到本机同时打开了 {proc_cnt} 个 CANoe 进程！\n"
                                f"Windows COM 只能绑定到最早启动的实例（当前为：{cur_name}），"
                                f"无法自动附着到后打开的 {tgt_name}，为保护您的仿真工程已禁止强制覆盖。\n\n"
                                f"解决方法：\n"
                                f"  1) 关闭其他 CANoe 窗口，只保留 {tgt_name}；或\n"
                                f"  2) 若需多开共存，请【先打开 {tgt_name} 作为第一个启动的 CANoe】，"
                                f"再打开其他仿真工程即可互不干扰。"
                            )
                        # Single non-FBL CANoe open -> never overwrite silently without user confirmation
                        confirm_msg = (
                            f"当前已打开的 CANoe 加载的是其他工程：\n  {cur_cfg}\n\n"
                            f"而本刷写工具目标工程为：\n  {target}\n\n"
                            "是否允许停止当前测量并切换加载上述 FBL 工程？\n"
                            "（点【否】将取消本次操作，不会改动您当前的 CANoe 工程）"
                        )
                        if allow_switch_confirm_cb is None or not allow_switch_confirm_cb(confirm_msg):
                            raise InterruptedError(f"用户拒绝覆盖当前打开的 CANoe 工程 ({cur_name})，已取消操作")
                        if running:
                            self.ensure_measurement_stopped()
                        self._log(f"[CANoe] 经用户确认，切换加载 FBL 工程: {target}")
                        self.app.Open(target)
                        time.sleep(1.5)
                        cur_cfg = str(getattr(self.app.Configuration, "FullName", "") or target)
                    elif not cur_cfg:
                        cur_name = str(getattr(self.app.Configuration, "Name", "") or "").strip()
                        if not cur_name:
                            self._log(f"[CANoe] 当前 CANoe 未加载工程，正在打开: {target}")
                            self.app.Open(target)
                            time.sleep(1.5)
                            cur_cfg = str(getattr(self.app.Configuration, "FullName", "") or target)

                return {
                    "version": ver,
                    "cfg_path": cur_cfg,
                    "running": bool(self.app.Measurement.Running),
                    "process_count": len(list_running_canoe_processes()),
                }
            except (
                CanoeComNotRegisteredError,
                CanoeNotRunningError,
                CanoeMultiInstanceConflictError,
                FileNotFoundError,
                InterruptedError,
            ):
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(0.8)
        raise RuntimeError(
            f"连接 CANoe COM 失败（请确认已手动打开 CANoe 16 并与本工具权限一致）: {last_exc}"
        )

    def sync_channel_mapping(self, vector_channel: int) -> Tuple[bool, str]:
        """Syncs the selected physical Vector channel to CANoe's CAN 1 Application Channel Mapping."""
        hw = get_channel_hw_info(vector_channel)
        if not hw or int(hw.get("hw_type", 0)) <= 0:
            return False, f"未找到 Vector 通道 CH{vector_channel} 的有效硬件信息，跳过自动通道同步"

        mapping_name = "CANoe"
        if self.app is not None:
            try:
                cm = str(getattr(self.app, "ChannelMappingName", "") or "").strip()
                if cm:
                    mapping_name = cm
            except Exception:
                pass

        ok, msg = sync_vector_appl_config(
            app_name=mapping_name,
            app_channel=0,  # FBL_test_ver100_v16.cfg uses CAN 1 (0-based index 0)
            hw_type=int(hw["hw_type"]),
            hw_index=int(hw["hw_index"]),
            hw_channel=int(hw["hw_channel"]),
        )
        if ok:
            self._log(f"[CANoe] 通道同步成功 ✓: {hw['name']} -> {mapping_name} CAN 1")
        else:
            self._log(f"[CANoe][告警] 自动同步通道至 {mapping_name} CAN 1 未成功（请核对 CANoe Hardware 通道映射）: {msg}")
        return ok, msg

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
