# CodexAutoResume

在 Windows 上监控一个本地 Codex 会话。任务因用量限制中断后，助手等待套餐额度恢复，复查会话状态，再向原会话提交一条继续指令。

**[下载 Windows x64 版](https://github.com/MrDarcy8/CodexAutoResume/releases/latest/download/CodexAutoResume.exe)** · [版本说明与文件校验值](https://github.com/MrDarcy8/CodexAutoResume/releases/latest) · [使用说明](./使用说明.txt)

## 开始使用

1. 打开 Windows 版 Codex，用 ChatGPT 账户登录并发起任务。
2. 运行 `CodexAutoResume.exe`，在下拉框里选择目标会话。新开的会话可以通过「刷新列表」找到。
3. 点击「开始监控」。看到「监控中」后可以最小化窗口。请保持电脑唤醒、联网，并尽量让 Codex 保持打开。

使用 EXE 无需另外安装 Python。助手不会修改电脑的休眠设置。关闭助手会停止监控。

## 什么时候会继续

- **只处理明确的额度错误。** 最新一轮必须是 `failed`，且错误码为 `usageLimitExceeded`。正常完成、手动停止、网络异常和等待审批都不会触发续跑。
- **等待服务端确认。** 结合 5 小时窗口和每周窗口检查套餐余量。即使倒计时归零，也会等待服务端允许使用。恢复后会预留约 10 秒供用户取消。
- **断线后自动恢复监控。** 开始监控后，遇到网络超时或暂时读不到登录状态，助手会分别等待 15 秒、30 秒，之后每 60 秒重试。重新连上后，会核对原账户、工作区、会话及最新额度。如果登录已过期，请在 Codex 登录原账户，助手会继续检测。
- **避免重复操作。** 如果已经手动继续、出现新一轮、账户发生变化或原会话有排队消息，助手会跳过旧任务或停止监控。每次中断最多尝试提交一次。
- **在原会话工作。** 如果桌面版正持有该会话，助手会使用 Codex 内置消息队列。若会话已释放，助手可通过本地 App Server 接手续跑。续跑再次触发用量限制时会重新等待，正常结束后请在原会话核对结果。

## 适用范围和限制

本项目是独立的第三方工具，适用于返回 5 小时额度窗口的本地会话。续跑仍会消耗账户用量，适用工作区的计费和审批设置。助手不会购买额度、兑换重置或自动使用 API 密钥。

继续指令会开启新一轮对话，无法恢复已退出的进程或未保存的内存状态。需要人工作答、授权或特定桌面工具的任务可能仍需手动处理。已经交给桌面版的指令须在 Codex 里停止。

助手使用 [Codex App Server](https://learn.chatgpt.com/docs/app-server) 读取状态和提交指令。限额与恢复流程使用隔离的本地模拟服务验证，包括连续两次限额、网络中断和登录信息短暂缺失。实验性队列接口可能随 Codex 更新而变化。

如果提交时断线，助手会重新检查原会话，继续监控后续轮次。若一直显示「等待会话更新」，请核对 Codex 里是否已收到指令。发送结果不确定时，助手不会自动重发同一轮。正常结束、主动停止和非限额的任务错误仍按原规则处理。

本机设置和防重记录位于 `%LOCALAPPDATA%\CodexAutoResume`。其中的 `monitor.log` 记录状态变化、重试时间和错误类别，不记录账户、会话内容或登录凭据。日志达到 128 KiB 后轮换，最多保留一份备份。

## 从源码运行

下面的 PowerShell 命令在仓库根目录执行。构建环境使用 Python 3.14 x64。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r .\src\requirements.txt
python .\src\app.py
```

## 测试和打包

```powershell
python -m unittest discover -s .\src -v
.\src\build.ps1
```

集成测试需要已安装 Windows 版 Codex，使用临时的 `CODEX_HOME` 和本机模拟服务。构建产物为仓库根目录下的 `CodexAutoResume.exe`。

## 自动发布

推送形如 `v1.0.0` 的版本标签会触发 [Windows 发布流程](https://github.com/MrDarcy8/CodexAutoResume/actions/workflows/release.yml)。GitHub Actions 在 Windows 环境里检出该标签的源码，运行监控单元测试、检查界面并打包。构建成功后，GitHub Releases 会提供 `CodexAutoResume.exe` 和 `SHA256SUMS.txt`。本机生成的 EXE 不进入 Git 历史。

下载后可在 PowerShell 里计算文件校验值，与同一版本的 `SHA256SUMS.txt` 对照。

```powershell
Get-FileHash .\CodexAutoResume.exe -Algorithm SHA256
```
