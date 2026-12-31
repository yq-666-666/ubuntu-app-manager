<p align="center">
  <img src="src/ubuntu-app-manager.svg" width="92" alt="应用管家的蓝紫色收纳盒图标">
</p>

<h1 align="center">应用管家 · Ubuntu App Manager</h1>

<p align="center">
  找到后来装的软件，放到桌面，在同一个窗口里更新或卸载。
</p>

<p align="center">
  <a href="https://github.com/yq-666-666/ubuntu-app-manager/releases/latest"><strong>下载 DEB 安装包</strong></a> ·
  <a href="docs/guide.md">使用指南</a> ·
  <a href="https://github.com/yq-666-666/ubuntu-app-manager/issues">反馈问题</a> ·
  <a href="README.en.md">English</a>
</p>

![应用管家在浅色模式下显示自己安装的应用、安装来源和桌面快捷方式](docs/images/personal.png)

装完 VLC 却找不到图标？打开管家，输入 `vlc`，点 **放到桌面**。以后想清理桌面，点 **已在桌面 ✓ · 移除** 即可保留播放器。要卸载软件本身，打开这一行的 **…** 菜单，核对软件包和关联项后再确认。

## 安装

1. 打开 [最新版发布页](https://github.com/yq-666-666/ubuntu-app-manager/releases/latest)，在 **Assets** 下载以 `_all.deb` 结尾的文件。
2. 使用 Ubuntu 的软件安装器打开它并确认安装。系统可能需要联网补齐依赖。
3. 按下 Super 键，在应用菜单搜索 **应用管家**。

也可以在下载目录打开终端安装。若要核对文件完整性，请一并下载同名的 `.sha256` 文件。

```bash
sha256sum -c ubuntu-app-manager_3.0.0-1_all.deb.sha256
sudo apt install ./ubuntu-app-manager_3.0.0-1_all.deb
```

这是独立社区项目，界面为简体中文。已在 Ubuntu 22.04 桌面验证，运行需要系统 Python 3.10+ 和 GTK 4.6+。安装包未签名，不添加 APT 软件源。校验和用于检查文件是否一致，安装前请确认下载来源。

## 可以管理什么

| 想做的事 | 在哪里操作 |
| --- | --- |
| 找到自己装过的软件 | 首页默认显示「自己安装」。可按名称、别名、来源和包名搜索，或切到「系统自带」和「全部应用」。 |
| 整理桌面 | 逐个或批量添加、移除快捷方式。支持收藏、列表、网格和深色模式。 |
| 检查更新 | 在「应用更新」查看版本和来源，勾选要更新的应用，核对变更后再提交。支持 APT、Snap、Flatpak 和部分独立 DEB。 |
| 安装下载的文件 | 把 DEB 拖进窗口查看包名和依赖。可为识别出的 AppImage 创建菜单入口。 |
| 管理命令行工具 | 按 `Ctrl + 7` 搜索用户命令和手动安装的 APT 工具（如 `gh`）。可查看版本、复制命令，更新或卸载归属明确的用户级 npm 包。 |
| 清理存储空间 | 按 `Ctrl + 8` 查看磁盘占用、分级清理建议（缓存、开发包缓存、系统日志/APT/Snap 旧版本）、逐层下钻隐藏目录、大文件排行和按应用空间统计。 |
| 卸载软件 | 在 **…** 中核对移除范围。卸载前检查运行状态，发现相关进程会提示先退出。卸载后复查软件包状态。Steam 启动器与[本地客户端清理](docs/guide.md#卸载软件包与清理-steam)分开确认。 |

归类依据是每台电脑自己的安装记录。随依赖安装的图形工具也可能出现在首页，分类可以手动调整。来源无法核实时，管家会限制可用操作。详见[识别规则、更新渠道和操作边界](docs/guide.md)。

<details>
<summary>查看命令行工具和批量更新的深色界面</summary>

![命令行工具页面，展示命令、安装来源和可用操作](docs/images/cli.png)

![确认批量更新前列出应用、版本和来源](docs/images/updates-confirm.png)

</details>

截图使用演示数据。软件名称、图标和版本仅用于演示。

## 从源码运行

```bash
sudo apt install git python3-gi python3-apt gir1.2-gtk-4.0
git clone https://github.com/yq-666-666/ubuntu-app-manager.git
cd ubuntu-app-manager
/usr/bin/python3 src/app_manager.py
```

- **仅为当前用户安装或更新**　运行 `./install.sh`，无需 sudo。用 `./uninstall.sh` 移除用户版，保留收藏和设置。
- **构建 DEB**　运行 `./build-deb.sh`，安装包和校验文件会写入 `dist/`。
- **运行测试**　按[贡献指南](CONTRIBUTING.md)安装测试依赖后执行 `./test.sh`。
- **移除系统版**　使用系统软件管理器，或执行 `sudo apt remove ubuntu-app-manager`。

用户版的菜单入口优先于系统版。切换安装方式前，请先关闭管家并移除旧入口。日常使用无需以管理员身份启动管家。

## 数据与权限

应用目录在本机生成。收藏、分类、更新渠道和视图偏好默认保存在 `~/.config/ubuntu-app-manager/`。进入更新页时，管家会按需查询软件商店、npm 和对应的发布渠道。刷新 APT 软件源与安装更新分开确认。

系统级安装和卸载可能要求授权。第三方 DEB 可以运行安装脚本，请先核对来源、包名、版本和依赖。网页应用卸载可能通过浏览器同步影响其他设备。

## 参与项目

欢迎通过 [Issues](https://github.com/yq-666-666/ubuntu-app-manager/issues) 反馈使用体验。提交问题时请附 Ubuntu 版本、安装方式和复现步骤，并从截图中遮住个人信息。

[贡献指南](CONTRIBUTING.md) · [安全反馈](SECURITY.md) · [MIT 许可证](LICENSE)
