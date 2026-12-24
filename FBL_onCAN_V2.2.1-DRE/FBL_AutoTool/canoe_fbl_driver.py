"""COM-free multi-instance CANoe 16 FBL driver using `/m FBL_AutoTool` + FDX UDP protocol.

Why FDX + `/m` instead of Windows COM:
- Windows COM (`CANoe.Application`) binds strictly to the FIRST launched CANoe64.exe
  process, making it impossible to control a second FBL CANoe instance when the user
  already has a simulation/logging CANoe project open.
- Launching a dedicated instance via `CANoe64.exe /f <_FBL_AutoTool_Runner.cfg> /m FBL_AutoTool`
  and controlling it over localhost FDX UDP (127.0.0.1:2899):
  1. Allows unlimited other CANoe projects (Simulation / Logging) to remain open untouched;
  2. Isolates Vector Hardware Application Channel Mapping under app name `"FBL_AutoTool"`
     so syncing the user's selected physical channel NEVER alters `"CANoe"` mapping;
  3. Eliminates Windows COM registration errors (`0x800401F3`) across colleague PCs;
  4. Never modifies customer's original `FBL_test_ver100_v16.cfg` or `FBLtest.xml`.
"""
from __future__ import annotations

import ctypes
import os
import re
import socket
import struct
import subprocess
import threading
import time
import winreg
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    from .report_parser import ParsedFblReport, is_report_xml_complete, parse_fbl_report_xml
    from .zcu_uds_client import get_channel_hw_info, sync_vector_appl_config
except ImportError:
    from report_parser import ParsedFblReport, is_report_xml_complete, parse_fbl_report_xml
    from zcu_uds_client import get_channel_hw_info, sync_vector_appl_config


CANOE_FBL_APP_NAME = "FBL_AutoTool"
DEFAULT_FDX_PORT = 2899

# CANoe FDX v2.0 binary protocol constants (verified against CANoe 16.8.6 CANoeFDX.h)
_FDX_SIGNATURE = 0x584446656F4E4143
_FDX_SEQ_UNUSED = 0x8000
_CMD_START = 0x0001
_CMD_STOP = 0x0002
_CMD_STATUS = 0x0004
_CMD_DATA_EXCHANGE = 0x0005
_CMD_DATA_REQUEST = 0x0006
_CMD_DATA_ERROR = 0x0007
_CMD_STATUS_REQUEST = 0x000A

STATE_NOT_RUNNING = 1
STATE_PRE_START = 2
STATE_RUNNING = 3
STATE_STOP = 4

_GROUP_CTRL = 10  # 6 x int32: RequestID, ResponseID, CANtype, Flash_start, FBLProgress, FBL_Result_LED
_GROUP_DRV = 11   # 512B UTF-8 string: FlashDriverFile
_GROUP_SEC = 12   # 512B UTF-8 string: SecurityFile
_GROUP_APP1 = 13  # 512B UTF-8 string: AppFile_1
_GROUP_CLEAR = 14 # 5 x 16B strings: AppFile_2..6

_RUNNER_CFG_NAME = "_FBL_AutoTool_Runner.cfg"
_RUNNER_FDX_NAME = "_FBL_AutoTool_FDX.xml"
_RUNNER_TSE_REL = r"Tse\_FBL_AutoTool_Env.tse"
_RUNNER_XML_REL = r"xml\_FBL_AutoTool_Test.xml"


@dataclass
class RunnerArtifacts:
    project_dir: Path
    runner_cfg: Path
    fdx_xml: Path
    runner_tse: Path
    runner_test_xml: Path
    fdx_port: int

    def cleanup(self) -> None:
        extras = [
            self.runner_cfg,
            self.runner_cfg.with_suffix(".stcfg"),
            self.fdx_xml,
            self.runner_tse,
            self.runner_tse.with_suffix(".sttse"),
            self.runner_test_xml,
        ]
        for p in extras:
            try:
                if p.is_file():
                    p.unlink()
            except Exception:
                pass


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


def find_canoe_exe(configured_exe: str = "") -> Optional[str]:
    """Locates CANoe64.exe without relying on Windows COM registration."""
    candidates: List[Path] = []
    if configured_exe:
        candidates.append(Path(configured_exe))

    for proc in list_running_canoe_processes():
        exe_p = proc.get("exe_path")
        if exe_p:
            candidates.append(Path(exe_p))

    for env_key in ("CANoe_InstallDir64", "CANoe_InstallDir", "CANoe_InstallDir32"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.append(Path(val) / "CANoe64.exe")
            candidates.append(Path(val) / "Exec64" / "CANoe64.exe")

    for reg_sub in (r"SOFTWARE\Vector\CANoe", r"SOFTWARE\WOW6432Node\Vector\CANoe"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_sub) as key:
                sub_names: List[str] = []
                idx = 0
                while True:
                    try:
                        sub_names.append(winreg.EnumKey(key, idx))
                        idx += 1
                    except OSError:
                        break
                # Prefer highest installed version (e.g. 16.0 before 15.0)
                for sub_name in sorted(sub_names, reverse=True):
                    try:
                        with winreg.OpenKey(key, sub_name) as sk:
                            p_val, _ = winreg.QueryValueEx(sk, "Path")
                            if p_val:
                                candidates.append(Path(p_val) / "Exec64" / "CANoe64.exe")
                                candidates.append(Path(p_val) / "Exec32" / "CANoe32.exe")
                    except OSError:
                        continue
        except OSError:
            continue

    for ver in ("16", "17", "18", "15"):
        candidates.append(Path(rf"C:\Program Files\Vector CANoe {ver}\Exec64\CANoe64.exe"))

    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _build_fdx_description_xml() -> str:
    return """<?xml version="1.0" encoding="utf-8"?>
<canoefdxdescription version="1.0">
  <datagroup groupID="10" size="24">
    <identifier>FblControl</identifier>
    <item type="int32" size="4" offset="0"><identifier>RequestID</identifier><sysvar name="RequestID" namespace="diagnostic" /></item>
    <item type="int32" size="4" offset="4"><identifier>ResponseID</identifier><sysvar name="ResponseID" namespace="diagnostic" /></item>
    <item type="int32" size="4" offset="8"><identifier>CANtype</identifier><sysvar name="CANtype" namespace="diagnostic" /></item>
    <item type="int32" size="4" offset="12"><identifier>Flash_start</identifier><sysvar name="Flash_start" namespace="diagnostic" /></item>
    <item type="int32" size="4" offset="16"><identifier>FBLProgress</identifier><sysvar name="FBLProgress" namespace="diagnostic" /></item>
    <item type="int32" size="4" offset="20"><identifier>FBL_Result_LED</identifier><sysvar name="FBL_Result_LED" namespace="diagnostic" /></item>
  </datagroup>
  <datagroup groupID="11" size="512">
    <identifier>FlashDriverFileGroup</identifier>
    <item type="string" size="512" offset="0"><identifier>FlashDriverFile</identifier><sysvar name="FlashDriverFile" namespace="diagnostic" /></item>
  </datagroup>
  <datagroup groupID="12" size="512">
    <identifier>SecurityFileGroup</identifier>
    <item type="string" size="512" offset="0"><identifier>SecurityFile</identifier><sysvar name="SecurityFile" namespace="diagnostic" /></item>
  </datagroup>
  <datagroup groupID="13" size="512">
    <identifier>AppFile1Group</identifier>
    <item type="string" size="512" offset="0"><identifier>AppFile_1</identifier><sysvar name="AppFile_1" namespace="diagnostic" /></item>
  </datagroup>
  <datagroup groupID="14" size="80">
    <identifier>ClearAppFiles</identifier>
    <item type="string" size="16" offset="0"><identifier>AppFile_2</identifier><sysvar name="AppFile_2" namespace="diagnostic" /></item>
    <item type="string" size="16" offset="16"><identifier>AppFile_3</identifier><sysvar name="AppFile_3" namespace="diagnostic" /></item>
    <item type="string" size="16" offset="32"><identifier>AppFile_4</identifier><sysvar name="AppFile_4" namespace="diagnostic" /></item>
    <item type="string" size="16" offset="48"><identifier>AppFile_5</identifier><sysvar name="AppFile_5" namespace="diagnostic" /></item>
    <item type="string" size="16" offset="64"><identifier>AppFile_6</identifier><sysvar name="AppFile_6" namespace="diagnostic" /></item>
  </datagroup>
</canoefdxdescription>
"""


def _build_single_case_test_xml(group_name: str, testcase_name: str) -> str:
    return f"""<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<testmodule title="Flash Test" version="1.0" editor="FBL_AutoTool" date="2026-12-23">
  <preparation>
    <capltestfunction name="BeforeTest" title="DFRTC001路径准备及格式校验"/>
  </preparation>
  <testgroup title="{group_name}">
    <capltestcase name="{testcase_name}" title="正常刷写" />
  </testgroup>
  <completion>
    <capltestfunction name="OverTest" title="关闭电源"/>
  </completion>
</testmodule>
"""


def prepare_fdx_runner_files(
    base_cfg_path: str,
    *,
    fdx_port: int = DEFAULT_FDX_PORT,
    group_name: str = "正向刷写",
    testcase_name: str = "Case_NormalFlash",
) -> RunnerArtifacts:
    """Generates isolated FDX-enabled runner config without altering customer's original files."""
    base_cfg = Path(base_cfg_path).resolve()
    if not base_cfg.is_file():
        raise FileNotFoundError(f"CANoe FBL 工程文件不存在: {base_cfg}")
    proj_dir = base_cfg.parent

    orig_cfg_bytes = base_cfg.read_bytes()

    # Locate original .tse referenced inside .cfg (default Tse\Test Environment_ver90.tse)
    m_tse = re.search(rb'<VFileName[^>]+>\s*1\s*"([^"]+\.tse)"', orig_cfg_bytes, re.I)
    if not m_tse:
        raise RuntimeError(f"无法在 {base_cfg.name} 中找到 Test Environment (.tse) 引用")
    orig_tse_rel = m_tse.group(1).decode("utf-8", errors="ignore")
    orig_tse_path = proj_dir / orig_tse_rel
    if not orig_tse_path.is_file():
        raise FileNotFoundError(f"未找到工程引用的测试环境文件: {orig_tse_path}")

    # 1. Write FDX description XML
    fdx_xml = proj_dir / _RUNNER_FDX_NAME
    fdx_xml.write_text(_build_fdx_description_xml(), encoding="utf-8")

    # 2. Write single-testcase FBL test XML (prevents any destructive/factory case from ever running)
    runner_test_xml = proj_dir / "Tse" / _RUNNER_XML_REL
    runner_test_xml.parent.mkdir(parents=True, exist_ok=True)
    runner_test_xml.write_text(_build_single_case_test_xml(group_name, testcase_name), encoding="utf-8")

    # 3. Derive .tse pointing to the single-testcase XML and clearing disabled Exec_Flags
    orig_tse_bytes = orig_tse_path.read_bytes()
    new_tse_bytes = orig_tse_bytes.replace(b'"xml\\FBLtest.xml"', f'"{_RUNNER_XML_REL}"'.encode("ascii"))
    runner_test_xml_bytes = str(runner_test_xml).encode("utf-8")
    new_tse_bytes = re.sub(
        rb'[^\r\n"]*Tse\\xml\\FBLtest\.xml',
        lambda _m: runner_test_xml_bytes,
        new_tse_bytes,
    )
    # Strip the entire "< 0 0 Flash Test ... >" Exec_Flags override tree (Vector CANoe default
    # when empty is 100% enabled for every testcase in _FBL_AutoTool_Test.xml)
    new_tse_bytes = re.sub(
        rb'< 0 0 Flash Test\r?\n(?:(?!End_Of_Testcase_Exec_Flags)[\s\S])*?(?=End_Of_Testcase_Exec_Flags(?:_W)?\b)',
        lambda _m: b'',
        new_tse_bytes,
    )
    runner_tse = proj_dir / _RUNNER_TSE_REL
    runner_tse.write_bytes(new_tse_bytes)

    # 4. Derive .cfg enabling FDX on dedicated port & pointing to derived .tse
    hil_pattern = re.compile(
        rb'VHILInterfaceMgrAnlyz 2 Begin_Of_Object\r?\n.*?End_Of_Object VHILInterfaceMgrAnlyz 2',
        re.S,
    )
    if not hil_pattern.search(orig_cfg_bytes):
        raise RuntimeError(f"无法在 {base_cfg.name} 中定位 FDX 配置段 (VHILInterfaceMgrAnlyz)")
    new_hil = (
        f'VHILInterfaceMgrAnlyz 2 Begin_Of_Object\r\n'
        f'5\r\n'
        f'1\r\n'
        f'<VFileName V9 QL> 1 "{_RUNNER_FDX_NAME}" \r\n'
        f'1\r\n'
        f'1\r\n'
        f'{int(fdx_port)}\r\n'
        f'0\r\n'
        f'3030\r\n'
        f'1\r\n'
        f'End_Of_Object VHILInterfaceMgrAnlyz 2'
    ).encode("ascii")
    new_cfg_bytes = hil_pattern.sub(lambda _m: new_hil, orig_cfg_bytes, count=1)
    new_cfg_bytes = new_cfg_bytes.replace(
        f'"{orig_tse_rel}"'.encode("utf-8"),
        f'"{_RUNNER_TSE_REL}"'.encode("ascii"),
    )

    runner_cfg = proj_dir / _RUNNER_CFG_NAME
    runner_cfg.write_bytes(new_cfg_bytes)

    return RunnerArtifacts(
        project_dir=proj_dir,
        runner_cfg=runner_cfg,
        fdx_xml=fdx_xml,
        runner_tse=runner_tse,
        runner_test_xml=runner_test_xml,
        fdx_port=int(fdx_port),
    )


class FdxClient:
    """Minimal CANoe FDX v2.0 UDP client (stdlib only, zero COM)."""

    def __init__(self, port: int = DEFAULT_FDX_PORT, host: str = "127.0.0.1") -> None:
        self.host = host
        self.port = int(port)

    @staticmethod
    def _pack_datagram(cmds: List[bytes]) -> bytes:
        hdr = struct.pack("<QBBHHBB", _FDX_SIGNATURE, 2, 0, len(cmds), _FDX_SEQ_UNUSED, 0, 0)
        return hdr + b"".join(cmds)

    @staticmethod
    def _parse_datagram(data: bytes) -> List[Tuple[int, bytes]]:
        if len(data) < 16:
            return []
        sig, _maj, _min, ncmd, _seq, _flags, _res = struct.unpack_from("<QBBHHBB", data, 0)
        if sig != _FDX_SIGNATURE:
            return []
        off = 16
        out: List[Tuple[int, bytes]] = []
        for _ in range(ncmd):
            if off + 4 > len(data):
                break
            csize, ccode = struct.unpack_from("<HH", data, off)
            if csize < 4 or off + csize > len(data):
                break
            out.append((ccode, data[off + 4: off + csize]))
            off += csize
        return out

    def _transact(self, cmds: List[bytes], want_code: Optional[int], timeout: float = 1.2) -> Optional[bytes]:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(self._pack_datagram(cmds), (self.host, self.port))
            if want_code is None:
                return None
            deadline = time.perf_counter() + timeout
            while True:
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    raise socket.timeout("FDX response timeout")
                sock.settimeout(rem)
                data, _ = sock.recvfrom(4096)
                for code, body in self._parse_datagram(data):
                    if code == want_code:
                        return body
                    if code == _CMD_DATA_ERROR and len(body) >= 4:
                        gid, err_code = struct.unpack_from("<HH", body, 0)
                        raise RuntimeError(f"FDX DataError (groupID={gid}, errorCode={err_code})")

    def get_measurement_state(self, timeout: float = 0.8) -> Optional[int]:
        """Returns 1=NotRunning, 2=PreStart, 3=Running, 4=Stop, or None if unreachable."""
        try:
            body = self._transact([struct.pack("<HH", 4, _CMD_STATUS_REQUEST)], want_code=_CMD_STATUS, timeout=timeout)
            return int(body[0]) if body else None
        except (socket.timeout, ConnectionResetError, OSError):
            return None

    def send_start(self) -> None:
        self._transact([struct.pack("<HH", 4, _CMD_START)], want_code=None)

    def send_stop(self) -> None:
        self._transact([struct.pack("<HH", 4, _CMD_STOP)], want_code=None)

    def write_group(self, group_id: int, payload: bytes) -> None:
        cmd = struct.pack("<HHHH", 8 + len(payload), _CMD_DATA_EXCHANGE, int(group_id), len(payload)) + payload
        self._transact([cmd], want_code=None)

    def read_group(self, group_id: int, timeout: float = 1.5) -> bytes:
        cmd = struct.pack("<HHH", 6, _CMD_DATA_REQUEST, int(group_id))
        body = self._transact([cmd], want_code=_CMD_DATA_EXCHANGE, timeout=timeout)
        if not body or len(body) < 4:
            raise RuntimeError(f"FDX 读取数据组 {group_id} 返回空数据")
        resp_gid, dsize = struct.unpack_from("<HH", body, 0)
        if resp_gid != int(group_id):
            raise RuntimeError(f"FDX 返回组号不匹配: 期望={group_id}, 实际={resp_gid}")
        return body[4: 4 + dsize]


def _pack_fixed_utf8(text: str, size: int) -> bytes:
    raw = (text or "").encode("utf-8")[: size - 1]
    return raw + b"\x00" * (size - len(raw))


def _unpack_cstr_utf8(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


_WM_CLOSE = 0x0010
_BM_CLICK = 0x00F5


def _pid_has_loaded_cfg_window(target_pid: int) -> bool:
    """Returns True once target_pid's main window displays a loaded .cfg title."""
    try:
        user32 = ctypes.windll.user32
        found = False

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _cb(hwnd, _lp):
            nonlocal found
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == target_pid and user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                if ".cfg" in buf.value.lower():
                    found = True
                    return False
            return True

        user32.EnumWindows(_cb, 0)
        return found
    except Exception:
        return True


def _dismiss_canoe_startup_dialogs(target_pid: int) -> List[str]:
    """Auto-accepts known benign CANoe modal dialogs (DISCLAIMER / System Info) strictly on target_pid."""
    dismissed: List[str] = []
    try:
        user32 = ctypes.windll.user32

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _cb(hwnd, _lp):
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value != target_pid or not user32.IsWindowVisible(hwnd):
                return True
            cbuf = ctypes.create_unicode_buffer(64)
            tbuf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cbuf, 64)
            user32.GetWindowTextW(hwnd, tbuf, 256)
            if cbuf.value != "#32770":
                return True
            title = tbuf.value.strip()
            if title not in ("DISCLAIMER", "System Info"):
                return True

            accept_hwnd = None
            dontshow_hwnd = None

            @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def _ccb(chwnd, _clp):
                nonlocal accept_hwnd, dontshow_hwnd
                cc = ctypes.create_unicode_buffer(64)
                ct = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(chwnd, cc, 64)
                user32.GetWindowTextW(chwnd, ct, 256)
                if cc.value == "Button":
                    txt = ct.value.strip()
                    if "Do not show" in txt or "Hide all messages" in txt:
                        dontshow_hwnd = chwnd
                    elif txt in ("I accept", "&I accept", "OK", "&OK"):
                        accept_hwnd = chwnd
                return True

            user32.EnumChildWindows(hwnd, _ccb, 0)
            if accept_hwnd:
                if dontshow_hwnd and title == "DISCLAIMER":
                    user32.PostMessageW(dontshow_hwnd, _BM_CLICK, 0, 0)
                    time.sleep(0.08)
                user32.PostMessageW(accept_hwnd, _BM_CLICK, 0, 0)
                dismissed.append(title)
            return True

        user32.EnumWindows(_cb, 0)
    except Exception:
        pass
    return dismissed


def _post_wm_close_to_pid(target_pid: int) -> None:
    try:
        user32 = ctypes.windll.user32

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _cb(hwnd, _lp):
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == target_pid and user32.IsWindowVisible(hwnd):
                user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            return True

        user32.EnumWindows(_cb, 0)
    except Exception:
        pass


class CanoeFblDriver:
    """Manages an isolated `/m FBL_AutoTool` CANoe 16 instance over FDX UDP.

    Never interacts with any other CANoe process open on the same machine.
    """

    def __init__(
        self,
        *,
        fdx_port: int = DEFAULT_FDX_PORT,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.fdx_port = int(fdx_port)
        self.fdx = FdxClient(port=self.fdx_port)
        self._log_cb = log_cb
        self._proc: Optional[subprocess.Popen] = None
        self._artifacts: Optional[RunnerArtifacts] = None
        self._active_channel_hw: Optional[Tuple[int, int, int]] = None
        self._active_base_cfg: str = ""
        self._last_ctrl_ints: Tuple[int, int, int] = (0x772, 0x77A, 1)

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    @property
    def managed_pid(self) -> Optional[int]:
        if self._proc is not None and self._proc.poll() is None:
            return int(self._proc.pid)
        return None

    def ping_status(self) -> Dict[str, Any]:
        """Non-intrusive FDX status check; never launches or touches other CANoe instances."""
        state = self.fdx.get_measurement_state(timeout=0.5)
        all_procs = list_running_canoe_processes()
        my_pid = self.managed_pid
        other_cnt = sum(1 for p in all_procs if p["pid"] != my_pid)
        return {
            "connected": state is not None,
            "running": state in (STATE_PRE_START, STATE_RUNNING),
            "state": state,
            "managed_pid": my_pid,
            "other_canoe_count": other_cnt,
            "fdx_port": self.fdx_port,
        }

    def sync_channel_mapping(self, vector_channel: int) -> Tuple[bool, Optional[Tuple[int, int, int]], str]:
        """Maps selected physical Vector channel ONLY to isolated app `'FBL_AutoTool'` CAN 1."""
        hw = get_channel_hw_info(vector_channel)
        if not hw or int(hw.get("hw_type", 0)) <= 0:
            return False, None, f"未找到 Vector 通道 CH{vector_channel} 的有效硬件信息，跳过自动同步"

        hw_tuple = (int(hw["hw_type"]), int(hw["hw_index"]), int(hw["hw_channel"]))
        ok, msg = sync_vector_appl_config(
            app_name=CANOE_FBL_APP_NAME,
            app_channel=0,
            hw_type=hw_tuple[0],
            hw_index=hw_tuple[1],
            hw_channel=hw_tuple[2],
        )
        if ok:
            self._log(f"[FBL-CANoe] 专属通道映射已同步 ✓: {hw['name']} -> {CANOE_FBL_APP_NAME} CAN 1（不影响其他 CANoe）")
        else:
            self._log(f"[FBL-CANoe][告警] 同步通道映射失败: {msg}")
        return ok, hw_tuple if ok else None, msg

    def ensure_fbl_instance(
        self,
        *,
        cfg_path: str,
        vector_channel: int,
        auto_sync_channel: bool = True,
        canoe_exe_path: str = "",
        group_name: str = "正向刷写",
        testcase_name: str = "Case_NormalFlash",
        boot_timeout_sec: float = 120.0,
    ) -> Dict[str, Any]:
        """Ensures our dedicated `/m FBL_AutoTool` FDX CANoe instance is running and ready.

        - Completely coexists with any other CANoe instances already open on the desktop.
        - Hot-swaps the physical hardware channel via xlSetApplConfig WITHOUT closing/restarting CANoe
          (CANoe 16 reloads `FBL_AutoTool` CAN 1 mapping fresh on every Measurement Start).
        """
        cur_state = self.fdx.get_measurement_state(timeout=0.5)
        abs_cfg = os.path.abspath(cfg_path)
        cfg_changed = (
            cur_state is not None
            and bool(self._active_base_cfg)
            and os.path.normcase(self._active_base_cfg) != os.path.normcase(abs_cfg)
        )

        if cur_state is not None and not cfg_changed:
            if auto_sync_channel:
                # Stop measurement first if active so CANoe releases the previous physical port
                if cur_state != STATE_NOT_RUNNING:
                    self.ensure_measurement_stopped(timeout_sec=12.0, cooldown_sec=0.3)
                ok, new_hw, _ = self.sync_channel_mapping(vector_channel)
                if ok and new_hw is not None:
                    if self._active_channel_hw is not None and new_hw != self._active_channel_hw:
                        self._log(
                            "[FBL-CANoe] 已免重启热切换物理通道 ✓"
                            "（无需关闭 FBL CANoe，下次启动 Measurement 自动绑定新通道）"
                        )
                    self._active_channel_hw = new_hw
            st = self.ping_status()
            self._log(
                f"[FBL-CANoe] 已复用到正在运行的专属 FBL 实例 "
                f"(FDX 127.0.0.1:{self.fdx_port}, state={st['state']})"
            )
            return st

        if cfg_changed:
            self._log("[FBL-CANoe] 检测到 FBL 工程路径已变更，重启专属 FBL 实例...")
            self.shutdown_managed_instance(cleanup_files=False)

        new_hw: Optional[Tuple[int, int, int]] = None
        if auto_sync_channel:
            ok, new_hw, _ = self.sync_channel_mapping(vector_channel)
            if not ok:
                new_hw = None

        exe = find_canoe_exe(canoe_exe_path)
        if not exe:
            raise FileNotFoundError(
                "未找到 CANoe64.exe，请在「高级与通讯设置」确认已安装 Vector CANoe 16。"
            )

        self._artifacts = prepare_fdx_runner_files(
            abs_cfg,
            fdx_port=self.fdx_port,
            group_name=group_name,
            testcase_name=testcase_name,
        )
        other_cnt = len(list_running_canoe_processes())
        coexist_note = f"（检测到 {other_cnt} 个其他 CANoe 工程已打开，将完全隔离共存、绝不干扰）" if other_cnt else ""
        self._log(f"[FBL-CANoe] 正在启动专属 FBL 实例 (/m {CANOE_FBL_APP_NAME}, FDX:{self.fdx_port})...{coexist_note}")

        self._proc = subprocess.Popen(
            [exe, "/f", str(self._artifacts.runner_cfg), "/m", CANOE_FBL_APP_NAME],
            cwd=str(Path(exe).parent),
        )
        self._active_channel_hw = new_hw
        self._active_base_cfg = abs_cfg
        self._log(f"[FBL-CANoe] 专属进程已拉起 (PID={self._proc.pid})，等待 FDX 就绪...")

        t0 = time.perf_counter()
        last_heartbeat = 0
        fdx_first_seen_t: Optional[float] = None
        while time.perf_counter() - t0 < boot_timeout_sec:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f"专属 FBL CANoe 进程 (PID={self._proc.pid}) 意外退出 (code={self._proc.returncode})，"
                    "请检查 CANoe License 或硬件连接。"
                )
            for dlg in _dismiss_canoe_startup_dialogs(self._proc.pid):
                self._log(f"[FBL-CANoe] 已自动确认启动弹窗: {dlg}")
            st = self.fdx.get_measurement_state(timeout=0.7)
            if st is not None:
                if fdx_first_seen_t is None:
                    fdx_first_seen_t = time.perf_counter()
                # Wait until .cfg main window finishes loading (not still on splash screen)
                if _pid_has_loaded_cfg_window(self._proc.pid) or (time.perf_counter() - fdx_first_seen_t >= 6.0):
                    time.sleep(0.8)
                    self._log(f"[FBL-CANoe] 专属 FBL 实例 FDX 就绪 ✓（耗时 {time.perf_counter() - t0:.1f}s, state={st}）")
                    return self.ping_status()
            elapsed_int = int(time.perf_counter() - t0)
            if elapsed_int >= last_heartbeat + 10:
                last_heartbeat = elapsed_int
                self._log(f"[FBL-CANoe] 专属 FBL CANoe 正在加载工程与校验 License... ({elapsed_int}s)")
            time.sleep(0.5)

        raise TimeoutError(
            f"等待专属 FBL CANoe (PID={self._proc.pid}, FDX:{self.fdx_port}) 就绪超时 ({boot_timeout_sec:.0f}s)，"
            "请查看 FBL CANoe 窗口是否弹出确认对话框。"
        )

    def ensure_measurement_stopped(self, timeout_sec: float = 15.0, cooldown_sec: float = 0.5) -> None:
        st = self.fdx.get_measurement_state(timeout=0.6)
        if st is None or st == STATE_NOT_RUNNING:
            return
        self._log("[FBL-CANoe] 正在停止专属 FBL Measurement 以释放硬件通道...")
        self.fdx.send_stop()
        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            st = self.fdx.get_measurement_state(timeout=0.8)
            if st is None or st == STATE_NOT_RUNNING:
                time.sleep(cooldown_sec)
                self._log("[FBL-CANoe] 专属 FBL Measurement 已完全停止 ✓")
                return
            time.sleep(0.25)
        raise TimeoutError(f"等待 FBL CANoe Measurement 停止超时 ({timeout_sec}s)")

    def ensure_measurement_running(self, timeout_sec: float = 30.0) -> None:
        st = self.fdx.get_measurement_state(timeout=0.8)
        if st is None:
            raise RuntimeError(f"专属 FBL CANoe FDX (127.0.0.1:{self.fdx_port}) 未就绪")
        if st == STATE_RUNNING:
            return
        self._log("[FBL-CANoe] 正在通过 FDX 启动 Measurement...")
        self.fdx.send_start()
        last_start_t = time.perf_counter()
        deadline = last_start_t + timeout_sec
        while time.perf_counter() < deadline:
            if self.managed_pid is not None:
                _dismiss_canoe_startup_dialogs(self.managed_pid)
            st = self.fdx.get_measurement_state(timeout=0.8)
            if st == STATE_RUNNING:
                time.sleep(1.0)  # Let CAPL & 0x54F NM frame settle
                self._log("[FBL-CANoe] Measurement 已启动 ✓")
                return
            # Re-send Start if CANoe was still finishing cfg init when first Start arrived
            if st == STATE_NOT_RUNNING and (time.perf_counter() - last_start_t) >= 4.0:
                self.fdx.send_start()
                last_start_t = time.perf_counter()
            time.sleep(0.3)
        raise TimeoutError(f"等待 FBL CANoe Measurement 启动超时 ({timeout_sec}s)，请查看 FBL CANoe Write 窗口")

    # ── FDX SysVar write & read-back verification ────────────────────────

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
        """Writes diagnostic::* SysVars via FDX and verifies every field via FDX DataRequest."""
        req_id = int(request_id)
        resp_id = int(response_id)
        ct = int(can_type)
        self._last_ctrl_ints = (req_id, resp_id, ct)

        abs_drv = os.path.abspath(flash_driver_path)
        abs_sec = os.path.abspath(security_dll_path)
        abs_app = os.path.abspath(app_path)

        self.fdx.write_group(_GROUP_CTRL, struct.pack("<iiiiii", req_id, resp_id, ct, 0, 0, 0))
        self.fdx.write_group(_GROUP_DRV, _pack_fixed_utf8(abs_drv, 512))
        self.fdx.write_group(_GROUP_SEC, _pack_fixed_utf8(abs_sec, 512))
        self.fdx.write_group(_GROUP_APP1, _pack_fixed_utf8(abs_app, 512))
        self.fdx.write_group(_GROUP_CLEAR, b"\x00" * 80)
        time.sleep(0.25)

        mismatches: List[str] = []
        raw_ctrl = self.fdx.read_group(_GROUP_CTRL)
        rb_req, rb_resp, rb_ct, _fs, _prog, _led = struct.unpack_from("<iiiiii", raw_ctrl, 0)
        if (rb_req, rb_resp, rb_ct) != (req_id, resp_id, ct):
            mismatches.append(f"控制参数期望=({req_id:#x},{resp_id:#x},{ct}), 实际=({rb_req:#x},{rb_resp:#x},{rb_ct})")

        for gid, label, exp in (
            (_GROUP_DRV, "FlashDriverFile", abs_drv),
            (_GROUP_SEC, "SecurityFile", abs_sec),
            (_GROUP_APP1, "AppFile_1", abs_app),
        ):
            actual = _unpack_cstr_utf8(self.fdx.read_group(gid))
            if actual.strip().lower() != exp.strip().lower():
                mismatches.append(f"{label}: 期望={exp!r}, 实际={actual!r}")

        if mismatches:
            raise RuntimeError("FDX 系统变量回读校验不一致: " + "; ".join(mismatches))

        self._log(
            f"[FBL-CANoe] FDX 系统变量写入并回读确认 ✓ | Req=0x{req_id:03X}, Resp=0x{resp_id:03X}, "
            f"CANtype={ct}, App={os.path.basename(abs_app)}"
        )

    def read_progress(self) -> int:
        try:
            raw_ctrl = self.fdx.read_group(_GROUP_CTRL, timeout=0.8)
            _req, _resp, _ct, _fs, prog, _led = struct.unpack_from("<iiiiii", raw_ctrl, 0)
            return int(prog)
        except Exception:
            return 0

    def trigger_flash_start(self) -> None:
        """Pulses diagnostic::Flash_start 0 -> 1 -> 0 to trigger FBLtest StartOnSysVar."""
        req_id, resp_id, ct = self._last_ctrl_ints
        self.fdx.write_group(_GROUP_CTRL, struct.pack("<iiiiii", req_id, resp_id, ct, 0, 0, 0))
        time.sleep(0.15)
        self.fdx.write_group(_GROUP_CTRL, struct.pack("<iiiiii", req_id, resp_id, ct, 1, 0, 0))
        time.sleep(0.35)
        self.fdx.write_group(_GROUP_CTRL, struct.pack("<iiiiii", req_id, resp_id, ct, 0, 0, 0))

    # ── Single flash round execution with 3-source monitoring ────────────

    @staticmethod
    def _snapshot_report_dirs(report_root: Path) -> Set[str]:
        if not report_root.is_dir():
            return set()
        return {p.name for p in report_root.iterdir() if p.is_dir()}

    def run_single_flash_round(
        self,
        *,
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
        """Triggers FBLtest via FDX Flash_start pulse and monitors via Report XML + FDX status."""
        report_root = Path(cfg_path).resolve().parent / "Report"
        before_dirs = self._snapshot_report_dirs(report_root)

        self.trigger_flash_start()
        self._log(
            f"[FBL-CANoe] 第 {round_idx}/{total_rounds} 轮刷写已通过 FDX 触发"
            "（Python 总线句柄已断开，零额外诊断干扰）"
        )

        t0 = time.perf_counter()
        last_progress = -1
        last_progress_change_t = t0
        detected_dir: Optional[Path] = None
        stall_warned = False

        while True:
            elapsed = time.perf_counter() - t0
            if cancel_event is not None and cancel_event.is_set():
                self._log(f"[FBL-CANoe] 收到停止请求，正在通过 FDX 中止第 {round_idx} 轮 Measurement...")
                try:
                    self.fdx.send_stop()
                except Exception:
                    pass
                raise InterruptedError("用户手动中止了刷写流程")

            st = self.fdx.get_measurement_state(timeout=0.8)
            if st != STATE_RUNNING:
                # CAPL calls stop() on fatal BeforeTest errors and still flushes a final XML report
                grace_deadline = time.perf_counter() + 2.5
                while time.perf_counter() < grace_deadline:
                    if report_root.is_dir():
                        cur_dirs = {p.name for p in report_root.iterdir() if p.is_dir()}
                        new_dirs = sorted(cur_dirs - before_dirs)
                        if new_dirs:
                            xml_path = report_root / new_dirs[-1] / "GACFBLTest_report.xml"
                            if is_report_xml_complete(str(xml_path)):
                                self._log(f"[FBL-CANoe] Measurement 已由脚本停止，已捕获并解析报告: {xml_path.parent.name}")
                                return parse_fbl_report_xml(
                                    str(xml_path),
                                    filter_stmin_fail=filter_stmin_fail,
                                    expect_ota_sync=expect_ota_sync,
                                )
                    time.sleep(0.25)
                raise RuntimeError(
                    f"专属 FBL CANoe Measurement 在刷写过程中停止 (state={st}) 且未生成完整报告，"
                    "请查看 FBL CANoe Write 窗口。"
                )

            # Source 1: FDX FBLProgress read-only polling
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
                        time.sleep(0.6)
                        if progress_cb:
                            progress_cb(100, time.perf_counter() - t0)
                        parsed = parse_fbl_report_xml(
                            str(xml_path),
                            filter_stmin_fail=filter_stmin_fail,
                            expect_ota_sync=expect_ota_sync,
                        )
                        self._log(f"[FBL-CANoe] 第 {round_idx}/{total_rounds} 轮报告已落盘: {xml_path.parent.name}")
                        return parsed

            # Source 3: Stall watchdog & overall timeout
            stall_sec = time.perf_counter() - last_progress_change_t
            if not stall_warned and stall_sec > 90.0 and elapsed > 30.0:
                stall_warned = True
                self._log(
                    f"[FBL-CANoe][告警] 进度已停留在 {prog}% 超过 90s（已运行 {elapsed:.0f}s），"
                    "请关注 FBL CANoe Trace/Write 窗口是否出现异常..."
                )
            if stall_sec > stall_timeout_sec and elapsed > stall_timeout_sec:
                try:
                    self.fdx.send_stop()
                except Exception:
                    pass
                raise TimeoutError(
                    f"第 {round_idx} 轮刷写进度停滞于 {prog}% 超过 {stall_timeout_sec:.0f}s，已中止。"
                    f"（目录: {detected_dir or '未生成'}）"
                )
            if elapsed > max_timeout_sec:
                try:
                    self.fdx.send_stop()
                except Exception:
                    pass
                raise TimeoutError(f"第 {round_idx} 轮刷写总耗时超过 {max_timeout_sec:.0f}s，已中止")

            time.sleep(0.5)

    def shutdown_managed_instance(self, *, cleanup_files: bool = True) -> None:
        """Stops measurement and closes ONLY our managed `/m FBL_AutoTool` PID."""
        try:
            self.ensure_measurement_stopped(timeout_sec=8.0, cooldown_sec=0.2)
        except Exception:
            pass
        if self._proc is not None:
            pid = self._proc.pid
            if self._proc.poll() is None:
                _post_wm_close_to_pid(pid)
                try:
                    self._proc.wait(timeout=6.0)
                except Exception:
                    try:
                        self._proc.terminate()
                        self._proc.wait(timeout=4.0)
                    except Exception:
                        try:
                            self._proc.kill()
                        except Exception:
                            pass
                self._log(f"[FBL-CANoe] 已关闭专属 FBL 实例 (PID={pid})，其他 CANoe 工程不受影响")
            self._proc = None
        self._active_channel_hw = None
        self._active_base_cfg = ""
        if cleanup_files and self._artifacts is not None:
            self._artifacts.cleanup()
            self._artifacts = None
