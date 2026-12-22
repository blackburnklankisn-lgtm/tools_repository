"""Standalone ZCU CAN-FD ISO-TP / UDS client (zero AIDT dependency).

Used ONLY in Stage A (pre-flash probe & ZCUR ESK 0x0203 backup) and Stage C
(post-flash ESK 0x0203 restore & verification). Must be physically disconnected
before Stage B (CANoe FBL flashing) so zero extra diagnostic traffic is ever
emitted during flashing.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import can

try:
    from .config_store import ZCU_PROFILES
except ImportError:
    from config_store import ZCU_PROFILES


# ── Verified GAC ZCU AES-128 Seed2Key (matches $27 01/02, 03/04, 11/12) ──
_GAC_ZCU_AES128_KEY = bytes.fromhex("AD599E126671B58207DE843CF5CCAF2D")

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)
_CANFD_DLC_CEILINGS = (8, 12, 16, 20, 24, 32, 48, 64)


def _ffmul(a: int, b: int) -> int:
    res = 0
    a &= 0xFF
    b &= 0xFF
    for _ in range(8):
        if b & 1:
            res ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return res


def _aes128_ecb_encrypt(block16: bytes, key16: bytes = _GAC_ZCU_AES128_KEY) -> bytes:
    w = [[0, 0, 0, 0] for _ in range(44)]
    for i in range(4):
        w[i] = [key16[4 * i], key16[4 * i + 1], key16[4 * i + 2], key16[4 * i + 3]]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[temp[1]], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
            temp[0] ^= _RCON[(i // 4) - 1]
        w[i] = [w[i - 4][j] ^ temp[j] for j in range(4)]

    round_keys = [
        [[w[r_idx * 4 + c][r] for c in range(4)] for r in range(4)]
        for r_idx in range(11)
    ]
    state = [[block16[4 * c + r] for c in range(4)] for r in range(4)]
    for r in range(4):
        for c in range(4):
            state[r][c] ^= round_keys[0][r][c]

    for rnd in range(1, 11):
        for r in range(4):
            for c in range(4):
                state[r][c] = _SBOX[state[r][c]]
        state[1] = state[1][1:] + state[1][:1]
        state[2] = state[2][2:] + state[2][:2]
        state[3] = state[3][3:] + state[3][:3]
        if rnd != 10:
            for c in range(4):
                s0, s1, s2, s3 = state[0][c], state[1][c], state[2][c], state[3][c]
                state[0][c] = _ffmul(0x02, s0) ^ _ffmul(0x03, s1) ^ s2 ^ s3
                state[1][c] = s0 ^ _ffmul(0x02, s1) ^ _ffmul(0x03, s2) ^ s3
                state[2][c] = s0 ^ s1 ^ _ffmul(0x02, s2) ^ _ffmul(0x03, s3)
                state[3][c] = _ffmul(0x03, s0) ^ s1 ^ s2 ^ _ffmul(0x02, s3)
        for r in range(4):
            for c in range(4):
                state[r][c] ^= round_keys[rnd][r][c]

    out = bytearray(16)
    for r in range(4):
        for c in range(4):
            out[4 * c + r] = state[r][c]
    return bytes(out)


def compute_zcu_seed_key(seed: bytes, security_level: int = 0x03) -> bytes:
    """Computes 4-byte GAC ZCU key from 4-byte seed.

    Level mapping:
      - $27 01 (Level 1) -> level_byte = 0x01
      - $27 03 (Level 2, ESK) -> level_byte = 0x02
      - $27 11 (Programming) -> level_byte = 0x11
    """
    seed4 = seed[:4].ljust(4, b"\x00")
    if seed4 == b"\x00\x00\x00\x00":
        return b"\x00\x00\x00\x00"
    level_byte = 0x02 if security_level == 0x03 else (security_level & 0xFF)
    block = bytearray([level_byte] * 16)
    block[0:4] = seed4
    cipher = _aes128_ecb_encrypt(bytes(block))
    temp = bytearray(16)
    for i in range(8):
        temp[i] = cipher[i] ^ cipher[15 - i]
    for i in range(4):
        temp[i] = temp[i] ^ temp[3 - i]
    return bytes(temp[:4])


def _pad_frame(raw: bytes, is_fd: bool, padding: int = 0xAA) -> bytes:
    n = len(raw)
    if not is_fd:
        return raw + bytes([padding] * max(0, 8 - n)) if n < 8 else raw[:8]
    for ceil in _CANFD_DLC_CEILINGS:
        if n <= ceil:
            return raw + bytes([padding] * (ceil - n))
    return raw[:64]


def _clean_ascii(data: bytes) -> str:
    return "".join(chr(b) if 32 <= b < 127 else "" for b in data).strip()


def _fmt_hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def list_vector_channels() -> List[Dict[str, Any]]:
    """Lists available Vector XL channels (including hardware mapping tuple) for GUI dropdown."""
    try:
        import can.interfaces.vector as vec
        out = []
        for cfg in vec.get_channel_configs():
            out.append({
                "channel_index": int(cfg.channel_index),
                "name": str(cfg.name),
                "is_on_bus": bool(cfg.is_on_bus),
                "hw_type": int(cfg.hw_type),
                "hw_index": int(cfg.hw_index),
                "hw_channel": int(cfg.hw_channel),
                "serial_number": int(getattr(cfg, "serial_number", 0) or 0),
            })
        return out
    except Exception:
        return [
            {
                "channel_index": i,
                "name": f"Vector Channel {i+1}",
                "is_on_bus": False,
                "hw_type": 0,
                "hw_index": 0,
                "hw_channel": i,
                "serial_number": 0,
            }
            for i in range(4)
        ]


def get_channel_hw_info(channel_index: int) -> Optional[Dict[str, Any]]:
    """Finds hardware tuple (hw_type, hw_index, hw_channel, name) for a given Vector channel index."""
    for ch in list_vector_channels():
        if int(ch["channel_index"]) == int(channel_index):
            return ch
    return None


def sync_vector_appl_config(
    *,
    app_name: str,
    app_channel: int,
    hw_type: int,
    hw_index: int,
    hw_channel: int,
) -> Tuple[bool, str]:
    """Synchronizes Vector XL Application Channel Mapping (e.g. CANoe CAN 1) and verifies read-back."""
    import ctypes
    try:
        from can.interfaces.vector import xldefine, xldriver
    except Exception as exc:
        return False, f"加载 Vector XL 驱动接口失败: {exc}"

    if int(hw_type) <= 0:
        return False, f"无效的 Vector 硬件类型 hw_type={hw_type}"

    app_bytes = (app_name or "CANoe").encode("ascii", errors="ignore") or b"CANoe"
    bus_type = xldefine.XL_BusTypes.XL_BUS_TYPE_CAN
    opened = False
    try:
        xldriver.xlOpenDriver()
        opened = True
        xldriver.xlSetApplConfig(
            app_bytes,
            int(app_channel),
            int(hw_type),
            int(hw_index),
            int(hw_channel),
            bus_type,
        )
        rb_type = ctypes.c_uint(0)
        rb_idx = ctypes.c_uint(0)
        rb_ch = ctypes.c_uint(0)
        xldriver.xlGetApplConfig(
            app_bytes,
            int(app_channel),
            ctypes.byref(rb_type),
            ctypes.byref(rb_idx),
            ctypes.byref(rb_ch),
            bus_type,
        )
        if (rb_type.value, rb_idx.value, rb_ch.value) != (int(hw_type), int(hw_index), int(hw_channel)):
            return (
                False,
                f"回读通道映射不一致：期望=({hw_type},{hw_index},{hw_channel})，"
                f"实际=({rb_type.value},{rb_idx.value},{rb_ch.value})",
            )
        return (
            True,
            f"Vector 驱动映射 [{app_bytes.decode()} CAN {int(app_channel)+1}] 已同步并回读确认 "
            f"(hwType={hw_type}, hwIndex={hw_index}, hwCh={hw_channel})",
        )
    except Exception as exc:
        return False, f"调用 xlSetApplConfig 同步 CANoe 通道失败: {exc}"
    finally:
        if opened:
            try:
                xldriver.xlCloseDriver()
            except Exception:
                pass


@dataclass
class EcuProbeInfo:
    zcu_type: str
    online: bool
    part_number: str = ""
    ecu_sw_version: str = ""
    supplier_sw_version: str = ""
    vin: str = ""
    flash_count_actual: Optional[int] = None
    flash_count_attempt: Optional[int] = None
    factory_mode: Optional[int] = None
    error: str = ""


class ZcuUdsClient:
    """Synchronous Vector XL CAN-FD ISO-TP UDS client with strict lifecycle."""

    def __init__(self, log_cb: Optional[Callable[[str], None]] = None) -> None:
        self._bus: Optional[can.Bus] = None
        self._is_fd: bool = True
        self._brs: bool = True
        self._padding: int = 0xAA
        self._log_cb = log_cb
        self._tx_lock = threading.Lock()
        self._nm_stop = threading.Event()
        self._nm_thread: Optional[threading.Thread] = None

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    @property
    def is_connected(self) -> bool:
        return self._bus is not None

    def _start_nm_keepalive(self) -> None:
        """Starts 200ms Classic-CAN 0x54F NM keep-alive (matches CANoe Trace 2)."""
        self._stop_nm_keepalive()
        self._nm_stop.clear()

        def _loop() -> None:
            nm_msg = can.Message(
                arbitration_id=0x54F,
                data=bytes.fromhex("4F 60 01 01 00 00 01 01"),
                is_extended_id=False,
                is_fd=False,  # Must be Classic CAN frame, not CAN-FD
            )
            while not self._nm_stop.is_set():
                with self._tx_lock:
                    if self._bus is None:
                        break
                    try:
                        self._bus.send(nm_msg)
                    except Exception:
                        break
                self._nm_stop.wait(0.2)

        self._nm_thread = threading.Thread(target=_loop, name="zcu-nm-54f", daemon=True)
        self._nm_thread.start()

    def _stop_nm_keepalive(self) -> None:
        self._nm_stop.set()
        if self._nm_thread is not None and self._nm_thread.is_alive():
            self._nm_thread.join(timeout=1.0)
        self._nm_thread = None

    def connect(
        self,
        *,
        channel: int = 0,
        nominal_bitrate: int = 500000,
        data_bitrate: int = 5000000,
        is_fd: bool = True,
        brs: bool = True,
        retries: int = 3,
        enable_nm_keepalive: bool = True,
    ) -> None:
        self.disconnect(cooldown_sec=0.0)
        self._is_fd = is_fd
        self._brs = brs and is_fd

        base_kwargs: Dict[str, Any] = {
            "interface": "vector",
            "channel": int(channel),
            "fd": is_fd,
            "receive_own_messages": False,
        }
        if is_fd:
            if nominal_bitrate == 500000 and data_bitrate == 5000000:
                base_kwargs.update({
                    "bitrate": 500000, "data_bitrate": 5000000,
                    "sjw_abr": 32, "tseg1_abr": 127, "tseg2_abr": 32,
                    "sjw_dbr": 5, "tseg1_dbr": 10, "tseg2_dbr": 5,
                })
            elif nominal_bitrate == 500000 and data_bitrate == 2000000:
                base_kwargs.update({
                    "bitrate": 500000, "data_bitrate": 2000000,
                    "sjw_abr": 32, "tseg1_abr": 127, "tseg2_abr": 32,
                    "sjw_dbr": 12, "tseg1_dbr": 27, "tseg2_dbr": 12,
                })
            else:
                base_kwargs["bitrate"] = nominal_bitrate
                base_kwargs["data_bitrate"] = data_bitrate
        else:
            base_kwargs["bitrate"] = nominal_bitrate

        last_exc: Optional[Exception] = None
        for attempt in range(1, max(1, retries) + 1):
            for app_name in ("CANoe", None):
                kwargs = dict(base_kwargs)
                # Must pass app_name=None explicitly; omitting it defaults to 'python-can' which fails on unmapped channels
                kwargs["app_name"] = app_name
                try:
                    self._bus = can.interface.Bus(**kwargs)
                    self._log(
                        f"[UDS] Vector CH{channel} 已连接 (FD={is_fd}, {nominal_bitrate//1000}k/"
                        f"{data_bitrate//1000000}M, BRS={self._brs}, app={app_name or 'default'})"
                    )
                    if enable_nm_keepalive:
                        self._start_nm_keepalive()
                        time.sleep(0.5)  # Give ECU 500ms to wake/stay active on 0x54F NM
                    return
                except Exception as exc:
                    last_exc = exc
            if attempt < retries:
                wait_s = 0.6 * attempt
                self._log(f"[UDS] 打开 Vector CH{channel} 第 {attempt} 次失败，{wait_s:.1f}s 后重试: {last_exc}")
                time.sleep(wait_s)

        raise RuntimeError(f"无法打开 Vector 硬件通道 CH{channel}: {last_exc}")

    def disconnect(self, cooldown_sec: float = 0.35) -> None:
        """Stops 0x54F NM thread, physically shuts down Vector XL bus handle and verifies release."""
        self._stop_nm_keepalive()
        with self._tx_lock:
            if self._bus is not None:
                try:
                    self._bus.shutdown()
                except Exception:
                    pass
                self._bus = None
                self._log("[UDS] Vector 硬件句柄已彻底关闭并释放（0x54F 唤醒帧已停止）")
                if cooldown_sec > 0:
                    time.sleep(cooldown_sec)
        assert self._bus is None

    def send_wakeup_frames(self, count: int = 3, interval_sec: float = 0.2) -> None:
        """Sends Classic-CAN ZCU NM wakeup frame 0x54F."""
        if self._bus is None:
            return
        msg = can.Message(
            arbitration_id=0x54F,
            data=bytes.fromhex("4F 60 01 01 00 00 01 01"),
            is_extended_id=False,
            is_fd=False,  # Must be Classic CAN frame
        )
        for i in range(count):
            with self._tx_lock:
                if self._bus is None:
                    break
                try:
                    self._bus.send(msg)
                except Exception:
                    break
            if i + 1 < count:
                time.sleep(interval_sec)

    # ── ISO-TP framing ───────────────────────────────────────────────────

    def _send_can(self, can_id: int, raw: bytes) -> None:
        assert self._bus is not None
        padded = _pad_frame(raw, self._is_fd, self._padding)
        msg = can.Message(
            arbitration_id=can_id,
            data=padded,
            is_extended_id=can_id > 0x7FF,
            is_fd=self._is_fd,
            bitrate_switch=self._brs,
        )
        with self._tx_lock:
            if self._bus is None:
                raise RuntimeError("Vector 通道已断开")
            self._bus.send(msg)

    def _isotp_send(self, tx_id: int, rx_id: int, payload: bytes) -> bool:
        assert self._bus is not None
        n = len(payload)
        if not self._is_fd:
            max_sf = 7
        else:
            max_sf = 62

        if n <= 7:
            self._send_can(tx_id, bytes([n]) + payload)
            return True
        if self._is_fd and n <= max_sf:
            self._send_can(tx_id, bytes([0x00, n]) + payload)
            return True

        # Multi-frame (FF + wait FC + CF)
        max_frame = 64 if self._is_fd else 8
        ff_head = bytes([0x10 | ((n >> 8) & 0x0F), n & 0xFF])
        first_chunk_len = max_frame - 2
        self._send_can(tx_id, ff_head + payload[:first_chunk_len])
        offset = first_chunk_len
        sn = 1

        while offset < n:
            fc = self._recv_frame(rx_id, timeout_sec=1.5)
            if fc is None or ((fc[0] >> 4) & 0xF) != 3:
                return False
            fs = fc[0] & 0xF
            if fs == 1:  # Wait
                continue
            if fs != 0:  # Overflow/abort
                return False
            bs = fc[1]
            stmin_raw = fc[2]
            if stmin_raw <= 0x7F:
                stmin_s = stmin_raw / 1000.0
            elif 0xF1 <= stmin_raw <= 0xF9:
                stmin_s = (stmin_raw - 0xF0) / 10000.0
            else:
                stmin_s = 0.005

            sent_in_block = 0
            while offset < n and (bs == 0 or sent_in_block < bs):
                if stmin_s > 0:
                    time.sleep(stmin_s)
                chunk = payload[offset: offset + (max_frame - 1)]
                self._send_can(tx_id, bytes([0x20 | (sn & 0x0F)]) + chunk)
                offset += len(chunk)
                sn = (sn + 1) & 0x0F
                sent_in_block += 1
        return True

    def _recv_frame(self, rx_id: int, timeout_sec: float) -> Optional[bytes]:
        assert self._bus is not None
        deadline = time.perf_counter() + timeout_sec
        while True:
            rem = deadline - time.perf_counter()
            if rem <= 0:
                return None
            msg = self._bus.recv(timeout=min(rem, 0.2))
            if msg is None:
                continue
            if msg.arbitration_id == rx_id:
                return bytes(msg.data)

    def _isotp_recv(self, tx_id: int, rx_id: int, timeout_sec: float = 1.5) -> Optional[bytes]:
        first = self._recv_frame(rx_id, timeout_sec)
        if not first:
            return None
        pci = (first[0] >> 4) & 0xF
        if pci == 0:  # SF
            sf_len = first[0] & 0xF
            if sf_len == 0 and len(first) >= 2:
                sf_len = first[1]
                return first[2: 2 + sf_len]
            return first[1: 1 + sf_len]
        if pci == 1:  # FF
            ff_len = ((first[0] & 0xF) << 8) | first[1]
            if ff_len == 0 and len(first) >= 6:
                ff_len = int.from_bytes(first[2:6], "big")
                buf = bytearray(first[6:])
            else:
                buf = bytearray(first[2:])
            # Send Flow Control (CTS, BS=0, STmin=0)
            self._send_can(tx_id, bytes([0x30, 0x00, 0x00]))
            expected_sn = 1
            while len(buf) < ff_len:
                cf = self._recv_frame(rx_id, timeout_sec=1.5)
                if not cf:
                    return None
                if ((cf[0] >> 4) & 0xF) != 2:
                    continue
                if (cf[0] & 0xF) != expected_sn:
                    continue
                expected_sn = (expected_sn + 1) & 0x0F
                rem = ff_len - len(buf)
                buf.extend(cf[1: 1 + rem])
            return bytes(buf[:ff_len])
        return None

    def send_uds(self, zcu_type: str, payload: bytes, timeout_sec: float = 1.5) -> Tuple[bool, bytes, str]:
        """Sends UDS request and waits for final response (handles NRC 0x78)."""
        if self._bus is None:
            return False, b"", "Vector 通道未连接"
        prof = ZCU_PROFILES[zcu_type.upper()]
        tx_id = int(prof["request_id"])
        rx_id = int(prof["response_id"])

        # Drain stale RX buffer
        while self._bus.recv(0.0) is not None:
            pass

        if not self._isotp_send(tx_id, rx_id, payload):
            return False, b"", "ISO-TP 发送失败或流控帧超时"

        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            rem = max(0.05, deadline - time.perf_counter())
            resp = self._isotp_recv(tx_id, rx_id, timeout_sec=rem)
            if resp is None:
                break
            if len(resp) >= 3 and resp[0] == 0x7F and resp[2] == 0x78:
                deadline = time.perf_counter() + 5.0
                continue
            if len(resp) >= 3 and resp[0] == 0x7F:
                return False, resp, f"NRC 0x{resp[2]:02X} ({_fmt_hex(resp)})"
            if resp and resp[0] == (payload[0] + 0x40):
                return True, resp, ""
            return False, resp, f"非预期响应: {_fmt_hex(resp)}"

        return False, b"", f"等待 0x{rx_id:03X} 响应超时 ({timeout_sec:.1f}s)"

    # ── High-level ZCU operations ────────────────────────────────────────

    def read_did(self, zcu_type: str, did: int) -> Tuple[bool, bytes, str]:
        ok, resp, err = self.send_uds(zcu_type, bytes([0x22, (did >> 8) & 0xFF, did & 0xFF]))
        if not ok:
            return False, b"", err
        if len(resp) < 3 or resp[1] != ((did >> 8) & 0xFF) or resp[2] != (did & 0xFF):
            return False, b"", f"DID 0x{did:04X} 回包不匹配: {_fmt_hex(resp)}"
        return True, resp[3:], ""

    def unlock_security(self, zcu_type: str, seed_sub: int = 0x03) -> Tuple[bool, str]:
        """Performs 10 03 Extended Session + 27 <seed_sub>/<seed_sub+1> unlock."""
        ok, _, err = self.send_uds(zcu_type, bytes([0x10, 0x03]))
        if not ok:
            return False, f"进扩展会话 (10 03) 失败: {err}"
        time.sleep(0.05)

        ok, resp, err = self.send_uds(zcu_type, bytes([0x27, seed_sub]))
        if not ok or len(resp) < 6:
            return False, f"请求安全种子 (27 {seed_sub:02X}) 失败: {err}"
        seed = resp[2:6]
        if seed == b"\x00\x00\x00\x00":
            self._log(f"[UDS] {zcu_type} 安全等级 0x{seed_sub:02X} 已处于解锁状态 (Seed=00 00 00 00)")
            return True, ""

        key = compute_zcu_seed_key(seed, security_level=seed_sub)
        key_sub = seed_sub + 1
        ok, _, err = self.send_uds(zcu_type, bytes([0x27, key_sub]) + key)
        if not ok:
            return False, f"安全密钥校验 (27 {key_sub:02X}) 失败: {err}"
        self._log(f"[UDS] {zcu_type} 安全访问 (27 {seed_sub:02X}/{key_sub:02X}) 解锁成功 ✓")
        return True, ""

    def probe_ecu_info(self, zcu_type: str) -> EcuProbeInfo:
        info = EcuProbeInfo(zcu_type=zcu_type.upper(), online=False)
        ok, _, err = self.send_uds(zcu_type, bytes([0x10, 0x01]), timeout_sec=1.2)
        if not ok:
            self._log(f"[UDS] 首次 10 01 无响应 ({err})，发送 0x54F 唤醒帧重试...")
            self.send_wakeup_frames(count=5, interval_sec=0.2)
            time.sleep(0.3)
            ok, _, err = self.send_uds(zcu_type, bytes([0x10, 0x01]), timeout_sec=1.5)
            if not ok:
                info.error = f"ECU ({zcu_type}) 无响应，请检查供电、接线及 ZCU 类型选择: {err}"
                return info

        info.online = True
        ok, raw, _ = self.read_did(zcu_type, 0xF187)
        if ok:
            info.part_number = _clean_ascii(raw)
        ok, raw, _ = self.read_did(zcu_type, 0xF189)
        if ok:
            info.ecu_sw_version = _clean_ascii(raw)
        ok, raw, _ = self.read_did(zcu_type, 0xF195)
        if ok:
            info.supplier_sw_version = _clean_ascii(raw)
        ok, raw, _ = self.read_did(zcu_type, 0xF190)
        if ok:
            info.vin = _clean_ascii(raw)
        ok, raw, _ = self.read_did(zcu_type, 0x0200)
        if ok and raw:
            info.flash_count_actual = int.from_bytes(raw, "big")
        ok, raw, _ = self.read_did(zcu_type, 0x0201)
        if ok and raw:
            info.flash_count_attempt = int.from_bytes(raw, "big")
        ok, raw, _ = self.read_did(zcu_type, 0x0110)
        if ok and raw:
            info.factory_mode = raw[0]
        return info

    def read_esk(self, zcu_type: str = "ZCUP") -> Tuple[bool, str, str]:
        """Unlocks $27 03/04 and reads ZCUR DID 0x0203 ESK (16 bytes)."""
        ok, err = self.unlock_security(zcu_type, seed_sub=0x03)
        if not ok:
            return False, "", err
        ok, raw, err = self.read_did(zcu_type, 0x0203)
        if not ok:
            return False, "", f"读取 ESK (22 02 03) 失败: {err}"
        return True, _fmt_hex(raw), ""

    def write_esk_and_verify(self, esk_hex: str, zcu_type: str = "ZCUP") -> Tuple[bool, str]:
        """Unlocks $27 03/04, writes DID 0x0203, and verifies read-back."""
        cleaned = esk_hex.replace(" ", "").upper()
        try:
            esk_bytes = bytes.fromhex(cleaned)
        except ValueError:
            return False, f"ESK HEX 格式无效: '{esk_hex}'"
        if len(esk_bytes) == 0:
            return False, "ESK 数据为空"

        ok, err = self.unlock_security(zcu_type, seed_sub=0x03)
        if not ok:
            return False, err

        ok, _, err = self.send_uds(zcu_type, bytes([0x2E, 0x02, 0x03]) + esk_bytes, timeout_sec=3.0)
        if not ok:
            return False, f"写入 ESK (2E 02 03) 失败: {err}"
        self._log(f"[UDS] 写入 ESK (2E 02 03, {len(esk_bytes)}B) 正响应 ✓，开始回读校验...")
        time.sleep(0.15)

        ok, rb, err = self.read_did(zcu_type, 0x0203)
        if not ok:
            return False, f"ESK 回读 (22 02 03) 失败: {err}"
        if rb != esk_bytes:
            return False, f"ESK 回读不一致！写入={_fmt_hex(esk_bytes)}，回读={_fmt_hex(rb)}"

        # Optional status DID 0x0204 check
        ok_st, raw_st, _ = self.read_did(zcu_type, 0x0204)
        st_note = f" (0x0204={_fmt_hex(raw_st)})" if ok_st and raw_st else ""
        self._log(f"[UDS] ESK 回读逐字节一致 ✓: {_fmt_hex(rb)}{st_note}")
        return True, f"ESK 回写与回读校验一致 ✓{st_note}"
