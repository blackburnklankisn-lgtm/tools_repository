"""Three-stage strictly isolated FBL + ESK migration orchestrator.

Stage A (Python UDS only, CANoe Measurement MUST be stopped):
  1. Ensure CANoe Measurement is stopped (free VN1630 hardware channel).
  2. Connect Vector XL -> probe ECU (F187 PartNumber L1 check + F195 date check).
  3. If ZCUP and ESK protection applies (auto < 261113 or force):
     unlock $27 03/04 -> read DID 0x0203 -> persist backup immediately.
  4. HARD GATE: physically disconnect Vector XL handle (assert not connected).

Stage B (CANoe 16 exclusive, ZERO Python CAN handles open):
  5. Write & read-back verify diagnostic::* SysVars and two-level TestModule Sequence.
  6. Start CANoe Measurement once -> execute Round 1 (and Round 2 if normal_x2/ota_x2)
     inside the same Measurement session. Early-stop immediately if Round 1 fails.
  7. Stop CANoe Measurement and verify Running==False + cooldown.

Stage C (Python UDS only, CANoe Measurement is stopped):
  8. Reconnect Vector XL -> verify ECU online -> if ESK write-back needed:
     unlock $27 03/04 -> write DID 0x0203 -> read-back verify + 0x0204 check.
  9. Read final versions (F189/F195/0200/0201) -> disconnect Vector XL.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import pythoncom

try:
    from .canoe_fbl_driver import CanoeFblDriver
    from .config_store import (
        BUS_TYPE_MAP,
        FLASH_MODES,
        ZCU_PROFILES,
        ConfigStore,
        evaluate_f195_version_date,
        is_esk_blank,
        is_recommended_cross_1113_mode,
    )
    from .gac_bin_parser import validate_flash_files
    from .report_parser import ParsedFblReport
    from .zcu_uds_client import EcuProbeInfo, ZcuUdsClient
except ImportError:
    from canoe_fbl_driver import CanoeFblDriver
    from config_store import (
        BUS_TYPE_MAP,
        FLASH_MODES,
        ZCU_PROFILES,
        ConfigStore,
        evaluate_f195_version_date,
        is_esk_blank,
        is_recommended_cross_1113_mode,
    )
    from gac_bin_parser import validate_flash_files
    from report_parser import ParsedFblReport
    from zcu_uds_client import EcuProbeInfo, ZcuUdsClient


@dataclass
class RunResult:
    success: bool
    stage_reached: str  # "INIT" | "STAGE_A" | "STAGE_B" | "STAGE_C" | "DONE"
    message: str
    zcu_type: str = ""
    pre_probe: Optional[EcuProbeInfo] = None
    post_probe: Optional[EcuProbeInfo] = None
    esk_backup_path: str = ""
    esk_backed_up_hex: str = ""
    esk_restored: bool = False
    esk_needed: bool = False
    esk_status_note: str = ""
    round_reports: List[ParsedFblReport] = field(default_factory=list)
    error_detail: str = ""


class FblOrchestrator:
    def __init__(
        self,
        store: ConfigStore,
        *,
        log_cb: Optional[Callable[[str], None]] = None,
        stage_cb: Optional[Callable[[str, str], None]] = None,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        esk_confirm_cb: Optional[Callable[[str], bool]] = None,
        mode_warning_cb: Optional[Callable[[str], Optional[bool]]] = None,
        mode_switched_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.store = store
        self._log_cb = log_cb
        self._stage_cb = stage_cb
        self._progress_cb = progress_cb
        self._esk_confirm_cb = esk_confirm_cb
        self._mode_warning_cb = mode_warning_cb
        self._mode_switched_cb = mode_switched_cb

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    def _stage(self, stage_code: str, desc: str) -> None:
        if self._stage_cb:
            self._stage_cb(stage_code, desc)

    def _progress(self, pct: int, text: str) -> None:
        if self._progress_cb:
            self._progress_cb(pct, text)

    # ── Standalone ESK operations (can run independently anytime) ────────

    def standalone_read_esk(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Stops CANoe measurement if running, reads ZCUR ESK 0x0203, saves backup."""
        pythoncom.CoInitialize()
        uds = ZcuUdsClient(log_cb=self._log)
        canoe = CanoeFblDriver(log_cb=self._log)
        try:
            zcu = cfg["zcu_type"].upper()
            if not ZCU_PROFILES[zcu]["supports_esk"]:
                return {"ok": False, "error": f"{zcu} 不支持防盗码 ESK (DID 0x0203)，仅 ZCUP (ZCUR) 需要读写 ESK"}

            try:
                canoe.connect(cfg_path=None, retries=1)
                canoe.ensure_measurement_stopped()
            except Exception:
                self._log("[提示] 未检测到运行中的 CANoe，将直接连接 Vector 通道读取 ESK")

            is_fd = cfg.get("bus_type", "CANFD") != "CAN"
            uds.connect(
                channel=int(cfg.get("vector_channel", 0)),
                nominal_bitrate=int(cfg.get("nominal_bitrate", 500000)),
                data_bitrate=int(cfg.get("data_bitrate", 5000000)),
                is_fd=is_fd,
                brs=bool(cfg.get("brs", True)),
            )
            probe = uds.probe_ecu_info(zcu)
            if not probe.online:
                return {"ok": False, "error": probe.error}

            ok, esk_hex, err = uds.read_esk(zcu)
            if not ok:
                return {"ok": False, "error": err, "probe": probe}

            bpath = self.store.save_esk_backup(
                zcu_type=zcu,
                esk_hex=esk_hex,
                part_number=probe.part_number,
                supplier_sw_version=probe.supplier_sw_version,
                ecu_sw_version=probe.ecu_sw_version,
                vin=probe.vin,
                note="手动读取备份",
            )
            blank = is_esk_blank(esk_hex)
            self._log(f"[ESK] 读取并已落盘备份: {bpath.name} | ESK={esk_hex}" + (" [警告: 全0/全FF!]" if blank else ""))
            return {
                "ok": True,
                "esk_hex": esk_hex,
                "is_blank": blank,
                "backup_path": str(bpath),
                "probe": probe,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            uds.disconnect(cooldown_sec=0.2)
            pythoncom.CoUninitialize()

    def standalone_write_esk(self, cfg: Dict[str, Any], esk_hex: str) -> Dict[str, Any]:
        """Stops CANoe measurement if running, writes ESK 0x0203 and verifies read-back."""
        pythoncom.CoInitialize()
        uds = ZcuUdsClient(log_cb=self._log)
        canoe = CanoeFblDriver(log_cb=self._log)
        try:
            zcu = cfg["zcu_type"].upper()
            if not ZCU_PROFILES[zcu]["supports_esk"]:
                return {"ok": False, "error": f"{zcu} 不支持防盗码 ESK (DID 0x0203)"}
            if is_esk_blank(esk_hex):
                return {"ok": False, "error": "拒绝写入全 00 / 全 FF 的空白 ESK，请选择有效历史备份"}

            try:
                canoe.connect(cfg_path=None, retries=1)
                canoe.ensure_measurement_stopped()
            except Exception:
                self._log("[提示] 未检测到运行中的 CANoe，将直接连接 Vector 通道回写 ESK")

            is_fd = cfg.get("bus_type", "CANFD") != "CAN"
            uds.connect(
                channel=int(cfg.get("vector_channel", 0)),
                nominal_bitrate=int(cfg.get("nominal_bitrate", 500000)),
                data_bitrate=int(cfg.get("data_bitrate", 5000000)),
                is_fd=is_fd,
                brs=bool(cfg.get("brs", True)),
            )
            probe = uds.probe_ecu_info(zcu)
            if not probe.online:
                return {"ok": False, "error": probe.error}

            ok, msg = uds.write_esk_and_verify(esk_hex, zcu)
            return {"ok": ok, "message": msg if ok else "", "error": "" if ok else msg, "probe": probe}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            uds.disconnect(cooldown_sec=0.2)
            pythoncom.CoUninitialize()

    # ── Main 3-stage one-click upgrade flow ──────────────────────────────

    def run_upgrade(
        self,
        cfg: Dict[str, Any],
        *,
        cancel_event: threading.Event,
        override_esk_hex: str = "",
    ) -> RunResult:
        pythoncom.CoInitialize()
        uds = ZcuUdsClient(log_cb=self._log)
        canoe = CanoeFblDriver(log_cb=self._log)

        zcu = cfg["zcu_type"].upper()
        prof = ZCU_PROFILES[zcu]
        slot = cfg["slots"][zcu]
        mode_key = cfg.get("flash_mode", "ota_x1")
        if mode_key not in FLASH_MODES:
            mode_key = "ota_x1"
        mode_cfg = FLASH_MODES[mode_key]
        bus_type = cfg.get("bus_type", "CANFD")
        can_type_val = BUS_TYPE_MAP[bus_type]
        esk_policy = cfg.get("esk_policy", "force")
        filter_stmin = bool(cfg.get("filter_stmin_fail", True))
        cfg_path = cfg.get("canoe_cfg_path", "")

        res = RunResult(success=False, stage_reached="INIT", message="", zcu_type=zcu)

        try:
            # Re-verify L1 file validation before touching hardware
            val = validate_flash_files(
                zcu_type=zcu,
                flash_driver_path=slot.get("flash_driver", ""),
                app_path=slot.get("app_file", ""),
                security_dll_path=slot.get("security_dll", ""),
                canoe_cfg_path=cfg_path,
            )
            if not val.ok_to_proceed:
                res.message = "文件防错阻断"
                res.error_detail = "\n".join(val.hard_errors)
                return res

            # ── STAGE A: Pre-flash probe & ESK backup ────────────────────
            res.stage_reached = "STAGE_A"
            self._stage("STAGE_A", "阶段 A：连接校验与刷前 ESK 备份（CANoe 停测）")
            self._progress(2, "检查并停止 CANoe Measurement...")

            canoe.connect(cfg_path=cfg_path)
            canoe.ensure_measurement_stopped(timeout_sec=15.0, cooldown_sec=0.5)

            if cancel_event.is_set():
                raise InterruptedError("用户手动中止了刷写流程")

            need_stage_a_uds = True  # Always probe F187/F195 for L1 online PartNumber anti-brick check
            esk_to_restore = override_esk_hex.strip()

            if need_stage_a_uds:
                self._progress(5, "阶段 A：打开 Vector 通道读取 ECU 版本与零件号...")
                is_fd = bus_type != "CAN"
                uds.connect(
                    channel=int(cfg.get("vector_channel", 0)),
                    nominal_bitrate=int(cfg.get("nominal_bitrate", 500000)),
                    data_bitrate=int(cfg.get("data_bitrate", 5000000)),
                    is_fd=is_fd,
                    brs=bool(cfg.get("brs", True)),
                )
                probe = uds.probe_ecu_info(zcu)
                res.pre_probe = probe
                if not probe.online:
                    raise RuntimeError(probe.error)

                self._log(
                    f"[阶段 A] ECU 在线 ✓ | PartNumber={probe.part_number}, "
                    f"F189={probe.ecu_sw_version}, F195={probe.supplier_sw_version}, "
                    f"刷写计数={probe.flash_count_actual}/{probe.flash_count_attempt}"
                )

                # L1 online hardware PartNumber anti-brick check
                app_pn = val.app_info.part_number if val.app_info else ""
                if probe.part_number and app_pn and probe.part_number != app_pn:
                    raise RuntimeError(
                        f"【联机零件号防错阻断】当前总线 ECU ({zcu}) 实读零件号为 '{probe.part_number}'，"
                        f"但所选 Application BIN 文件零件号为 '{app_pn}'！极可能接错板子或选错文件，已中止刷写。"
                    )

                # Check flash mode safety when upgrading from a pre-2026-11-13 version
                ver_dec = evaluate_f195_version_date(probe.supplier_sw_version)
                self._log(f"[阶段 A] 升级前 F195 版本信息: {probe.supplier_sw_version or '未知'} ({ver_dec.reason})")
                if ver_dec.is_before_cutoff is True and not is_recommended_cross_1113_mode(mode_key):
                    warn_text = (
                        f"检测到升级前供应商软件版本 {probe.supplier_sw_version} "
                        f"（日期 {ver_dec.parsed_date_str} 早于 2026-11-13）！\n\n"
                        f"当前所选刷写模式为：{mode_cfg['label']}\n"
                        "跨 2026-11-13 版本升级强烈建议使用以下两种模式之一以确保 A/B 分区同步更新：\n"
                        f"  • {FLASH_MODES['ota_x1']['label']}\n"
                        f"  • {FLASH_MODES['normal_x2']['label']}\n\n"
                        "点击【是】自动切换为“OTA 刷写流程（单次下载 + A/B 分区同步）”继续；\n"
                        "点击【否】坚持按当前“单次正常刷写”继续；\n"
                        "点击【取消】中止升级并返回界面自行修改刷写模式。"
                    )
                    self._log(f"[阶段 A][告警] 版本早于 2026-11-13 且所选模式为 '{mode_key}'，弹窗提示用户确认。")
                    if self._mode_warning_cb is not None:
                        choice = self._mode_warning_cb(warn_text)
                        if choice is None:
                            raise InterruptedError("因版本早于 2026-11-13，用户取消升级以重新选择刷写模式")
                        if choice is True:
                            mode_key = "ota_x1"
                            mode_cfg = FLASH_MODES[mode_key]
                            self._log(f"[阶段 A] 已按用户确认自动切换刷写模式为: {mode_cfg['label']}")
                            if self._mode_switched_cb is not None:
                                self._mode_switched_cb(mode_key)
                        else:
                            self._log(f"[阶段 A][警告] 用户确认继续使用当前模式: {mode_cfg['label']}")

                # Decide ESK protection: ZCUP always reads before flash & writes back + verifies after flash unless skipped
                if prof["supports_esk"] and esk_policy != "skip":
                    res.esk_needed = True
                    self._log("[阶段 A] 已启用 ZCUR ESK (0x0203) 强制备份与刷后回写校验闭环。")

                    if not esk_to_restore:
                        self._progress(8, "阶段 A：过 27 03/04 读取并备份 ZCUR ESK (02 03)...")
                        ok_esk, esk_hex, err_esk = uds.read_esk(zcu)
                        if not ok_esk:
                            raise RuntimeError(f"刷写前读取 ESK 失败（为防 ESK 丢失已中止刷写）: {err_esk}")

                        bpath = self.store.save_esk_backup(
                            zcu_type=zcu,
                            esk_hex=esk_hex,
                            part_number=probe.part_number,
                            supplier_sw_version=probe.supplier_sw_version,
                            ecu_sw_version=probe.ecu_sw_version,
                            vin=probe.vin,
                            note=f"刷写前自动备份 (F195={probe.supplier_sw_version})",
                        )
                        res.esk_backup_path = str(bpath)
                        res.esk_backed_up_hex = esk_hex
                        esk_to_restore = esk_hex
                        self._log(f"[阶段 A] ESK 已落盘备份 ✓: {bpath.name} | {esk_hex}")
                        if is_esk_blank(esk_hex):
                            self._log(
                                "[阶段 A][提示] 当前 ECU 刷前读出的 ESK 为未写入/无效值（全00/全FF/00 11..FF），"
                                "ZCUR 固件 2E 02 03 禁止写入此类无效值(NRC 0x31)，刷写后将自动跳过 ESK 回写。"
                            )
                else:
                    if not prof["supports_esk"]:
                        res.esk_status_note = f"不适用（{zcu} 无 ESK 0x0203）"
                    else:
                        res.esk_status_note = "未回写（用户选择跳过 ESK）"
                    self._log(f"[阶段 A] {zcu} 跳过 ESK 保护 (supports_esk={prof['supports_esk']}, policy={esk_policy})")

                # ★ HARD GATE: physically release Vector XL handle before Stage B!
                uds.disconnect(cooldown_sec=0.4)
                if uds.is_connected:
                    raise RuntimeError("安全门禁失败：Vector 句柄未能释放，拒绝启动 CANoe 刷写")

            if cancel_event.is_set():
                raise InterruptedError("用户手动中止了刷写流程")

            # ── STAGE B: CANoe 16 exclusive flashing (ZERO Python bus access) ─
            res.stage_reached = "STAGE_B"
            rounds = int(mode_cfg["rounds"])
            self._stage("STAGE_B", f"阶段 B：CANoe 独占刷写（{mode_cfg['label']}，Python 零总线访问）")
            self._progress(12, "配置 CANoe 系统变量与目标测试用例...")

            tm = canoe.select_single_testcase(
                group_name=mode_cfg["group_name"],
                testcase_name=mode_cfg["testcase_name"],
            )
            # Start Measurement BEFORE writing SysVars: CANoe resets SysVars with
            # startValue (notably diagnostic::CANtype startValue="0") on Measurement.Start().
            canoe.ensure_measurement_running(timeout_sec=25.0)
            canoe.configure_fbl_sysvars(
                request_id=int(prof["request_id"]),
                response_id=int(prof["response_id"]),
                can_type=can_type_val,
                flash_driver_path=slot["flash_driver"],
                app_path=slot["app_file"],
                security_dll_path=slot["security_dll"],
            )
            # Let CANoe's 0x54F NM frames settle and ensure SysVars propagate to CAPL
            time.sleep(0.8)

            for r_idx in range(1, rounds + 1):
                if cancel_event.is_set():
                    raise InterruptedError("用户手动中止了刷写流程")
                if r_idx > 1:
                    self._log(f"[阶段 B] 第 {r_idx - 1} 轮刷写通过 ✓，等待 2.5s 后在同一 Measurement 中启动第 {r_idx} 轮...")
                    time.sleep(2.5)

                base_pct = 15 + int(((r_idx - 1) / rounds) * 75)
                span_pct = int(75 / rounds)

                def _on_round_prog(fbl_pct: int, elapsed_s: float) -> None:
                    overall = min(90, base_pct + int((max(0, min(100, fbl_pct)) / 100.0) * span_pct))
                    self._progress(
                        overall,
                        f"阶段 B：第 {r_idx}/{rounds} 轮刷写中 ({fbl_pct}%) | 本轮已耗时 {elapsed_s:.0f}s",
                    )

                report = canoe.run_single_flash_round(
                    tm=tm,
                    cfg_path=cfg_path,
                    round_idx=r_idx,
                    total_rounds=rounds,
                    filter_stmin_fail=filter_stmin,
                    expect_ota_sync=bool(mode_cfg["is_ota"]),
                    cancel_event=cancel_event,
                    progress_cb=_on_round_prog,
                )
                res.round_reports.append(report)
                self._log(f"[阶段 B] 第 {r_idx}/{rounds} 轮结果: {report.summary}")
                if report.filtered_stmin_items:
                    self._log(f"[阶段 B] 已过滤 STmin 提示 ({len(report.filtered_stmin_items)} 条): {report.filtered_stmin_items[0]}")

                if not report.effective_passed:
                    fail_lines = []
                    for f in report.real_failures[:5]:
                        hint = f" -> 建议: {f.nrc_hint}" if f.nrc_hint else ""
                        fail_lines.append(f"[{f.section}] {f.message}{hint}")
                    res.message = f"第 {r_idx}/{rounds} 轮刷写失败（已早停）"
                    res.error_detail = "\n".join(fail_lines)
                    return res

            self._progress(92, "阶段 B 完成，停止 CANoe Measurement 释放通道...")
            canoe.ensure_measurement_stopped(timeout_sec=15.0, cooldown_sec=0.6)

            # ── STAGE C: Post-flash ESK restore & final verification ─────
            res.stage_reached = "STAGE_C"
            self._stage("STAGE_C", "阶段 C：刷后校验与 ESK 回写确认")
            self._progress(94, "阶段 C：重连 Vector 通道校验刷后状态...")

            is_fd = bus_type != "CAN"
            uds.connect(
                channel=int(cfg.get("vector_channel", 0)),
                nominal_bitrate=int(cfg.get("nominal_bitrate", 500000)),
                data_bitrate=int(cfg.get("data_bitrate", 5000000)),
                is_fd=is_fd,
                brs=bool(cfg.get("brs", True)),
            )
            time.sleep(0.5)
            post_probe = uds.probe_ecu_info(zcu)
            res.post_probe = post_probe
            if not post_probe.online:
                raise RuntimeError(f"刷写后重新连接 ECU 失败: {post_probe.error}")

            self._log(
                f"[阶段 C] 刷后 ECU 在线 ✓ | F189={post_probe.ecu_sw_version}, "
                f"F195={post_probe.supplier_sw_version}, 刷写计数={post_probe.flash_count_actual}/{post_probe.flash_count_attempt}"
            )

            if res.esk_needed and esk_to_restore and not is_esk_blank(esk_to_restore):
                self._progress(97, "阶段 C：过 27 03/04 回写 ESK (02 03) 并回读校验...")
                ok_wr, wr_msg = uds.write_esk_and_verify(esk_to_restore, zcu)
                if not ok_wr:
                    raise RuntimeError(
                        f"刷写已成功，但 ESK 回写失败（备份仍保存在 {res.esk_backup_path}，可随时点“回写 ESK”补写）: {wr_msg}"
                    )
                res.esk_restored = True
                res.esk_status_note = f"已回写并逐字节校验一致 ✓ ({esk_to_restore})"
                self._log(f"[阶段 C] {wr_msg}")
            elif res.esk_needed and esk_to_restore and is_esk_blank(esk_to_restore):
                res.esk_status_note = (
                    f"未回写（刷前 ECU 未写入有效 ESK: {esk_to_restore}，固件禁止写入无效值 NRC 0x31，已安全跳过）"
                )
                self._log(f"[阶段 C][提示] {res.esk_status_note}")
            elif res.esk_needed:
                res.esk_status_note = "未回写（未获取到有效 ESK 数据）"
                self._log("[阶段 C][告警] 未获取到 ESK 数据，跳过 2E 02 03。")
            else:
                self._log(f"[阶段 C] ESK 状态: {res.esk_status_note or '未触发回写'}")

            uds.disconnect(cooldown_sec=0.2)
            res.stage_reached = "DONE"
            res.success = True
            pre_f195 = (res.pre_probe.supplier_sw_version if res.pre_probe else "") or "未知"
            post_f195 = post_probe.supplier_sw_version or post_probe.ecu_sw_version or "未知"
            esk_tag = " | ESK 已回写并校验一致 ✓" if res.esk_restored else f" | ESK: {res.esk_status_note or '未回写'}"
            res.message = (
                f"全部升级流程成功完成 ✓（共 {rounds} 轮刷写通过 | "
                f"升级前供应商版本(0xF195): {pre_f195} -> 升级后供应商版本(0xF195): {post_f195}）"
                f"{esk_tag}"
            )
            self._progress(100, res.message)
            self._stage("DONE", res.message)
            return res

        except InterruptedError as exc:
            res.message = str(exc)
            res.error_detail = str(exc)
            self._log(f"[中止] {exc}")
            return res
        except Exception as exc:
            res.message = f"{res.stage_reached} 执行异常"
            res.error_detail = str(exc)
            self._log(f"[错误] {res.stage_reached}: {exc}")
            return res
        finally:
            try:
                uds.disconnect(cooldown_sec=0.1)
            except Exception:
                pass
            try:
                if canoe.app is not None and bool(canoe.app.Measurement.Running):
                    canoe.ensure_measurement_stopped(timeout_sec=10.0, cooldown_sec=0.2)
            except Exception:
                pass
            pythoncom.CoUninitialize()
