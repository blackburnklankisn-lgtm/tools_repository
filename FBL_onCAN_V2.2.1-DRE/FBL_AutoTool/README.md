# ZCU FBL 一键刷写与 ESK 保护工具（独立发布版）

> 本工具完全独立于 AIDT，所有代码、打包 EXE、配置与备份数据均位于 `FBL_AutoTool/` 目录内，**零修改客户原版 `FBL_test_ver100_v16.cfg`**，可直接随整个 `FBL_onCAN_V2.2.1-DRE` 目录打包分发给团队其他同事使用。
>
> 📖 **面向同事的完整操作步骤、防错规则与 FAQ 请直接阅读**：[ZCU_FBL一键刷写工具使用指南.md](./ZCU_FBL一键刷写工具使用指南.md)

---

## 快速启动（免 Python 环境）
1. 手动打开 **CANoe 16** 并加载上级目录 `FBL_test_ver100_v16.cfg`。
2. 双击 **`start_fbl_tool.bat`**（自动优先启动独立打包好的 `dist\ZCU_FBL_AutoTool\ZCU_FBL_AutoTool.exe`），或直接运行该 EXE。

## 重新打包 EXE（仅开发者更新代码后需要）
双击 `build_exe.bat` 即可重新生成 `dist\ZCU_FBL_AutoTool\ZCU_FBL_AutoTool.exe`。

## 核心功能摘要

1. **三阶段物理隔离状态机（解决通道冲突 & 刷写期零额外诊断报文）**：
   - **阶段 A（CANoe 停测，仅 Python UDS）**：读取 ECU `0xF187` 零件号执行联机防错核对；读取 `0xF195` 记录升级前供应商版本；若为 ZCUP（默认强制开启），经 `$27 03/04` 读取 `DID 0x0203`（ESK）并立即落盘保存至 `data/esk_backups/`；随后**强制物理断开并释放 Vector XL 句柄**。
   - **阶段 B（CANoe 16 独占，Python 零总线访问）**：通过 `ITSTestModule7` COM 接口写入并回读确认 `diagnostic::*` 系统变量，精准启用目标测试组与用例（关闭全部其他干扰项），在同一轮 Measurement 内连续执行 2 次（或单次/OTA）刷写，第 1 轮失败立即早停。
   - **阶段 C（CANoe 停测，仅 Python UDS）**：确认 ECU 重启在线，经 `$27 03/04` 安全解锁后将阶段 A 备份的 ESK 写入 `DID 0x0203` 并回读逐字节核对。
2. **三层防错机制（防刷错 ZCUD/ZCUP 导致变砖）**：
   - **L1 硬阻断（不可跳过）**：① 文件名后缀冲突（`_zcud` vs `_zcup`）；② BIN 二进制头冲突（FlashDriver `"LD"`/`"RP"` 标识、App 14 位零件号 `8047004`/`8047005`，改名也能拦住）；③ 联机实读 ECU `0xF187` 与 App BIN 零件号不一致。
   - **L2 白名单与配对弹窗确认（自由选择，弹窗确认可放行）**：
     - ZCUP 推荐：`OTA_dev_FlashDrv_zcup.bin` / `OTA_FlashDrv_zcup.bin`、`OTA_AY5T_zcup.bin` / `OTA_dev_AY5T_zcup.bin`
     - ZCUD 推荐：`OTA_dev_FlashDrv_zcud.bin` / `OTA_FlashDrv_zcud.bin`、`OTA_AY5T_zcud.bin` / `OTA_dev_AY5T_zcud.bin`
     - 同时检查 FlashDriver 与 App 的 `dev` / 非 `dev` 目标区间配对。
3. **体验与报告优化**：
   - 默认总线类型为 **`CANFD`**，自动记住总线、通道、波特率、刷写模式及 **ZCUP / ZCUD 分槽位文件路径**。
   - 一键切换 `ZCUP (0x772/0x77A)` ↔ `ZCUD (0x771/0x779)` 自动适配请求/响应 ID 与防错规则。
   - 解析 `GACFBLTest_report.xml` 时自动过滤 `STmin=0x03 != 0x00` 温馨提示，不再误判为刷写失败；若出现真实失败，自动定位失败阶段、原始响应与 NRC 中文排障建议。
   - 提供独立的「仅读取并备份 ESK」与「从历史备份回写 ESK」按钮，任何中途断电或异常场景均可一键补写。

---

## 二、快速使用

### 方式 1：Python 环境运行
1. 安装 Python 3.9+（自带 tkinter）与 Vector XL 驱动。
2. 安装极简依赖（仅 2 个包）：
   ```bat
   pip install -r requirements.txt
   ```
3. 手动打开 **CANoe 16** 并加载上级目录的 `FBL_test_ver100_v16.cfg`（保持与本工具相同的 Windows 权限级别）。
4. 双击 `start_fbl_tool.bat` 启动工具。

### 方式 2：打包成免 Python 安装版分发给同事
在已安装依赖的机器上双击 `build_exe.bat`（需 `pip install pyinstaller`），会在 `dist/ZCU_FBL_AutoTool/` 生成独立可执行文件，之后其他同事直接双击 `start_fbl_tool.bat` 即可运行，无需安装 Python。

---

## 三、数据目录说明
- `data/config.json`：界面配置与 ZCUP/ZCUD 分槽位文件路径记忆
- `data/esk_backups/ESK_*.json`：每次读取的 ZCUR ESK (0x0203) 持久化备份
- `data/logs/fbl_tool_YYYYMMDD.log`：每日运行与故障排查日志
