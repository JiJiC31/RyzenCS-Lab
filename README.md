# RyzenCS-Lab

针对 AMD Ryzen 9000（Zen 5）处理器的 Windows 桌面端 V/F 特性采集、Curve Shaper 拟合与稳定性压测工具。

## 目录与数据隔离

- 所有运行数据与状态保存在程序同级 `data/` 目录，不写注册表、不写系统 `AppData`、不安装额外内核驱动、不刷写 BIOS（SMU 写入仅在当前会话生效，重启后自动还原 BIOS 设置）。
- 仓库源码不包含第三方闭源工具。使用便携版或自行从源码运行时，需将以下工具放在程序根目录：
  - `hwinfo/HWiNFO64.exe`
  - `SMUDebugTool_v1.45/`（含 `ZenStates-Core.dll`）
  - `y-cruncher v0.8.7.9547b/`（含 `y-cruncher.exe`）

## 使用说明

1. 在 BIOS 中按需放宽 PBO 功耗墙，在 `HWiNFO64`（Sensors-only）设置中开启 `Shared Memory Support`。
2. 以管理员权限运行 `RyzenCS-Lab.exe`（或源码目录下双击 `启动工具.bat`）：
   - **V/F 曲线与 CS 建议**：自动完成 30–86°C 三温区 100 MHz 扫频，绘制实时预期曲线并给出带单调约束的 Curve Shaper 建议，检测相邻倍频电压倒挂风险。
   - **稳定性验证**：调用 `y-cruncher` 执行 `1T / 2T` 逐核轮巡与启停负载冲击，记录 `20°C–95°C × 36×–58×` 覆盖状态，同步解析 Windows `WHEA-Logger`（Event ID 18/19）日志定位异常核心。

## 从源码运行与测试

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
