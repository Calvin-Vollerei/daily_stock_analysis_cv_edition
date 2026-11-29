# 桌面端更新（已安装用户）

## 为什么不直接用安装包覆盖

安装包（NSIS）在已有安装的机器上会先运行**上一版的卸载器**。本项目的数据库、`.env` 与日志都在安装目录内（`<安装目录>\data\`、`.env`），卸载器会按目录清理，升级一次就可能连数据一起删掉。

另外实测：已有安装时安装包的静默模式（`/S`）在 Windows 上会等到超时并以退出码 2 结束，磁盘上一个文件都不写——它卡在旧卸载器那一步。

所以：**首次安装用安装包，之后的更新用 `scripts/update-dsa.ps1`**。

## 更新脚本做什么

1. 通过 GitHub Releases 查最新版本（API 被限流时回退到发布页跳转）；
2. 下载对应版本的安装包；
3. 用 7-Zip（`7za.exe`，脚本会自动获取）把安装包**解开**——electron-builder 打出的 NSIS 是可解包的，里面就是完整的应用目录；
4. 只替换 `resources\app.asar` 与 `resources\backend\`；
5. 写入 `resources\VERSION`，然后重启应用。

替换前的旧程序备份在 `%TEMP%\dsa-update\backup-<时间>\`，`.env`、`data\`、`logs\` 一律不动。

## 用法

应用内更新：**设置 → 关于 → 检查更新**，发现新版本后点「立即更新」，应用会自行关闭、替换文件并重启。

命令行更新：

```powershell
# 检查是否有新版
powershell -NoProfile -ExecutionPolicy Bypass -File .\update-dsa.ps1 -CheckOnly

# 更新并重启
powershell -NoProfile -ExecutionPolicy Bypass -File .\update-dsa.ps1

# 指定安装目录 / 离线使用本地安装包 / 更新后不自动启动
.\update-dsa.ps1 -InstallDir 'D:\dsa\Daily'
.\update-dsa.ps1 -InstallerPath .\daily-stock-analysis-windows-installer-v3.35.0-cv-edition-patch6.exe
.\update-dsa.ps1 -NoRestart
```

脚本同时发布在 Release 的 Assets 里（`update-dsa.ps1`、`7za.exe`），不需要克隆仓库。

## 版本标记

更新脚本会在 `<安装目录>\resources\VERSION` 写入当前版本（例如 `v3.35.0-cv-edition-patch5`）。老的安装没有这个文件，第一次跑更新会当作「未知版本」直接覆盖一次，之后就按标记比较。

## 已知限制

- 需要能访问 GitHub（直连或代理）。
- 更新只覆盖程序文件；`installer.nsh`、NSIS 产物等安装期行为的变化（例如快捷方式、卸载登记）不会随之改变——这类变化仍需要一次完整安装。
- 安装包未签名，SmartScreen 会提示；脚本更新不触发 SmartScreen，因为它只解包不执行安装器。
