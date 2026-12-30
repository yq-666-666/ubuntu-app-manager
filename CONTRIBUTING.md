# 参与开发 · Contributing

欢迎提交中文或英文 Issue 和 Pull Request。反馈问题时请注明 Ubuntu 版本、桌面环境、安装方式、软件来源和复现步骤。截图中请遮住私有路径、账号和下载地址。涉及权限、删除范围或下载来源的问题请先看[安全反馈](SECURITY.md)。

## 开发环境

在 Ubuntu 中使用系统 Python，以便加载发行版提供的 GTK 和 APT 绑定。下列软件包覆盖应用运行、界面测试和 DEB 构建。只运行应用时，依赖见[项目首页](README.md)。

```bash
sudo apt install python3-gi python3-apt gir1.2-gtk-4.0 gir1.2-atspi-2.0 \
  apt-utils pkexec bubblewrap xvfb xauth x11-utils desktop-file-utils \
  shared-mime-info adwaita-icon-theme fonts-noto-cjk librsvg2-common
/usr/bin/python3 src/app_manager.py
```

在仓库根目录以普通用户运行下面的命令。

```bash
./test.sh
./test.sh tests.test_install tests.test_catalog
./build-deb.sh
(cd dist && sha256sum -c *.deb.sha256)
```

`test.sh` 使用临时 HOME 和 Xvfb。涉及软件包安装、卸载和更新的集成测试在断网的 Bubblewrap 环境里执行，使用临时包数据库和软件源。npm 集成测试还需要在 PATH 中找到 Node.js 和标准 npm 安装目录。缺少相应工具或无法创建命名空间时，这些测试会显示跳过原因。请检查测试输出中的 `skipped` 数量。

## 代码位置

| 路径 | 职责 |
| --- | --- |
| [src/app_manager.py](src/app_manager.py)、[src/ui_widgets.py](src/ui_widgets.py)、[src/style.css](src/style.css) | 窗口、列表与网格、共用控件和主题 |
| [src/catalog.py](src/catalog.py)、[src/cli_tools.py](src/cli_tools.py)、[src/cli_npm.py](src/cli_npm.py) | 软件发现、初装分类、CLI 归属和 npm 环境识别 |
| [src/operations.py](src/operations.py)、[src/local_apps.py](src/local_apps.py) | 快捷方式、卸载预览和文件归属检查 |
| [src/updates.py](src/updates.py)、[src/update_view.py](src/update_view.py) | 更新计划、确认、执行和结果核对 |
| [src/apt_updates.py](src/apt_updates.py)、[src/store_updates.py](src/store_updates.py)、[src/release_updates.py](src/release_updates.py) | APT、Snap、Flatpak 和独立 DEB 的更新渠道 |
| [src/deb_install.py](src/deb_install.py)、[src/deb_view.py](src/deb_view.py) | 本地安装包检查、APT 预演和安装界面 |
| [src/web_uninstall.py](src/web_uninstall.py)、[src/background_browser.py](src/background_browser.py) | 网页应用卸载、后台窗口和会话隔离 |
| [tests/](tests/) | 单元测试、GTK 交互测试和隔离安装测试 |

## 提交更改

- 如果修复错误，请增加覆盖复现步骤的回归测试。若改动界面，请附使用演示数据的截图。
- 新增安装、更新或卸载方式时，覆盖取消、确认后目标变化、依赖变化和异常中断。不要在测试里操作真实软件或浏览器配置。
- 添加运行时文件时，同步更新 [install.sh](install.sh)、[uninstall.sh](uninstall.sh) 和[安装测试](tests/test_install.py)。
- 构建脚本只打包列出的程序和资源。Git 副本默认使用最近提交的时间戳，源码归档可手动指定 `SOURCE_DATE_EPOCH`。复现安装包请使用相同的提交、时间戳和打包工具版本。

## English

Issues and pull requests are welcome in Chinese or English. Use the Ubuntu dependency and test commands above from the repository root. Run tests as a regular user. The suite uses Xvfb, a temporary home, and offline Bubblewrap integration tests when available. Check skipped tests. Include regression coverage and anonymized screenshots for UI changes. Use the [private reporting channel](SECURITY.md) for security issues.
