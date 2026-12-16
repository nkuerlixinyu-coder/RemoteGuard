# RemoteGuard

让 Windows 电脑上的 UU 远程一直连得上。断开时自动恢复：先修网络，再重启 UU，还不行才考虑重启电脑（默认关闭）。

<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/online-dark.png">
  <img src="docs/online-light.png" width="760" alt="主界面：左边是过去 24 小时的表盘，右边是三步恢复和运行记录">
</picture></p>

截图里的名字和记录是演示数据。

适合放在家里、宿舍或实验室，需要随时从外面连回去的电脑。

> 这是个人项目，不是 UU 远程的官方程序，和网易没有关系。它用到了 UU 没有公开的接口，UU 更新后可能查不到在线状态，这时会改看本机的连接来判断。

## 下载

在[发布页](../../releases/latest)下载。需要 64 位的 Windows 10（1803 及以后）或 11，并且已经装好、登录了 UU 远程。

- **`RemoteGuard-…-setup.exe`**：安装版，推荐。更新时直接运行新的安装版，设置和登录都会保留。
- **`RemoteGuard-…-portable.zip`**：绿色版，完整解压后打开 `RemoteGuard.exe`。

程序没有数字签名，第一次打开时 Windows 可能提示“已保护你的电脑”，点“更多信息”，再点“仍要运行”。发布页的文件由 GitHub 用这里的代码自动打包，过程可以在 [Actions](../../actions) 里看到。

日常在 Windows 11 上使用。每次发布前，会自动在全新的 Windows 上安装、打开、更新、卸载一遍，并用 Windows 自带的杀毒扫描。Windows 10 还没有实际用过，遇到问题欢迎提 [Issue](../../issues)。

## 使用

1. 用手机上的 UU 远程扫码，账号要和这台电脑上登录的一样。它会自动认出这台电脑。
2. 点“开启守护”。

之后开机就运行，不用登录 Windows，关掉窗口也继续。更详细的说明在程序文件夹里的 `使用说明.html`。

## 断开后会怎么做

<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/offline-dark.png">
  <img src="docs/offline-light.png" width="760" alt="离线时：正在进行第二步，重启 UU">
</picture></p>

| 情况 | 处理 |
| --- | --- |
| 上不了网 | 一步一步来：刷新 DNS、重新获取 IP；开了“TUN 防失联”时重开 Clash 的 TUN，内核卡住就结束它；重启网卡；最后关掉 TUN |
| 网络要登录（校园网、酒店） | 只提醒，等你登录 |
| UU 没在运行 | 等 90 秒，防止是它在更新，然后重启 UU |
| 平台显示离线 | 满 30 秒后重启 UU。看起来有人正在远程时，最多先等 10 分钟 |
| 断网或离线满 30 分钟 | 重启电脑，还不行每 30 分钟再重启一次，最多 5 次，**默认关闭** |

每一步之后都会重新检查，恢复了就停。拿不准的时候不动手。

重启电脑前有 60 秒倒计时，可以取消。你指定的程序在忙时不重启。重启次数记在本机，一次断开最多重启 5 次（可改），恢复后稳定 1 小时次数清零。网卡的变化（有线断开、Wi-Fi 自动连上了哪个网络）也会记下来，方便查原因。

## 隐私和权限

- 守护平时只联系 UU 自己的服务器 `api.nrd.nie.163.com`，查这台电脑在不在线。查不到时，才访问小米和微软的两个测试网页，判断是不是断网。
- 登录信息加密存在本机，只能在这台电脑上解开，不会发到别处。
- 守护以系统身份运行，因为重启服务和网卡需要这个权限，没登录 Windows 时也要能工作。安装版会把程序放在普通软件改不了的位置，所以更推荐。

## 自己打包

需要 Windows 和 Python 3.11：

```powershell
python 源码\build.py
```

它会先跑测试，再在 `打包` 文件夹里生成上面两个文件。

## 许可

[GPL-3.0](LICENSE)。UU 的接口和签名规则移植自 [VallierDev/uu-remote-linux](https://github.com/VallierDev/uu-remote-linux)，感谢作者。用到的其他开源组件，许可原文在程序的 `_internal\第三方许可.txt` 里。

## 友情链接

- [LINUX DO](https://linux.do)
