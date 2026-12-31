# Ubuntu App Manager · 应用管家

[简体中文](README.md) · [Download a DEB](https://github.com/yq-666-666/ubuntu-app-manager/releases/latest) · [Contributing](CONTRIBUTING.md)

Ubuntu App Manager is a GTK 4 desktop app for finding installed software, managing shortcuts, and reviewing updates and removals. The interface is in **Simplified Chinese**. This is an independent community project.

![Installed applications, sources and shortcut actions](docs/images/personal.png)

## Install

Download the file ending in `_all.deb` from [Releases](https://github.com/yq-666-666/ubuntu-app-manager/releases/latest), open it with your software installer and search for **应用管家** in the application menu. The unsigned DEB comes with a separate SHA-256 checksum and adds no APT repository. Verify the source before installing.

Tested on Ubuntu 22.04 Desktop. Requires the system Python 3.10 or later, PyGObject, python3-apt and GTK 4.6 or later.

## First steps

- **自己安装** shows graphical apps added after the desktop was installed. **系统自带** shows preinstalled apps. Missing installation records can affect this classification. Use **…** to correct it.
- **放到桌面** creates a desktop shortcut. Removing that shortcut keeps the application installed. Use **…** to review uninstall options.
- The manager checks for running apps before confirmation and again before removal. If it detects a related process in your session, it asks you to exit the app and retry. It also verifies the installation status after removing an APT, Snap or Flatpak package.
- For native Steam, exit the client first. Removing Valve’s launcher also removes its packaged repository configuration. Moving local Steam files to the trash requires separate confirmation. Search for `steam` to review files left by an earlier uninstall.
- **应用更新** (`Ctrl + 5`) checks supported APT, Snap, Flatpak, standalone DEB and npm updates. Review the proposed changes before confirming. Refreshing APT sources requires a separate action.
- **安装 DEB** (`Ctrl + 6`) previews a local package and its dependencies. Only install packages you trust.
- **命令行工具** (`Ctrl + 7`) lists user commands and recognized tools installed manually via APT, such as GitHub CLI (`gh`). Press Enter to copy a unique match. APT commands are read-only here. Use APT to update or remove them.
- **存储空间** (`Ctrl + 8`) analyzes disk usage, separates safe caches from personal data, drills into hidden dot-folders with plain explanations, finds large files, and groups storage by application. User cleanups move items to Trash after confirmation; system cleanups (APT cache, systemd journal, disabled Snap revisions) require authorization.

The catalog is built locally. Preferences default to `~/.config/ubuntu-app-manager/`. Opening the updates view may contact package stores, npm and upstream release providers. Some operations require system authorization. Browser sync may propagate web app removal to other devices.

## Run from source

```bash
sudo apt install git python3-gi python3-apt gir1.2-gtk-4.0
git clone https://github.com/yq-666-666/ubuntu-app-manager.git
cd ubuntu-app-manager
/usr/bin/python3 src/app_manager.py
```

Run `./install.sh` for a per-user installation and `./uninstall.sh` to remove it. Per-user launchers take precedence over system packages. Remove the DEB version with `sudo apt remove ubuntu-app-manager`.

Run `./test.sh` after installing the [test dependencies](CONTRIBUTING.md). Build a DEB and checksum under `dist/` with `./build-deb.sh`. Run the app and the build scripts as an ordinary user.

[User guide in Chinese](docs/guide.md) · [Report an issue](https://github.com/yq-666-666/ubuntu-app-manager/issues) · [Security](SECURITY.md) · [MIT license](LICENSE)
