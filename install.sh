#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(dirname -- "$(readlink -f -- "$0")")"
SOURCE_DIR="$PROJECT_DIR/src"
DATA_DIR="${XDG_DATA_HOME:-${HOME:?}/.local/share}"
[[ $DATA_DIR = /* ]] || { echo "用户数据目录必须是绝对路径" >&2; exit 1; }
INSTALL_DIR="$DATA_DIR/ubuntu-app-manager"
DESKTOP_DIR="$DATA_DIR/applications"
ICON_THEME="$DATA_DIR/icons/hicolor"
FILES=(app_info.py self_update.py catalog.py cli_files.py cli_npm.py cli_tools.py operations.py running_apps.py local_apps.py steam_cleanup.py storage_rules.py storage_scan.py storage_charts.py storage_view.py browser_window.py background_browser.py web_uninstall.py ui_widgets.py update_model.py apt_updates.py store_updates.py release_http.py release_sources.py release_providers.py release_vendors.py release_updates.py release_view.py updates.py update_view.py deb_install.py deb_view.py style.css ubuntu-app-manager.svg)
if (( $# > 1 )) || [[ $# = 1 && $1 != --with-background && $1 != --stage-deb ]]; then
    echo "用法：./install.sh [--with-background]" >&2
    exit 2
fi
TARGET_DIR="$INSTALL_DIR"
if [[ ${1:-} == --stage-deb ]]; then
    # 打包在全新的临时目录中复用同一份文件列表，不运行缓存更新器。
    [[ $DATA_DIR == */usr/share && ! -e $DATA_DIR && ! -L $DATA_DIR ]] || exit 2
    TARGET_DIR=/usr/share/ubuntu-app-manager
fi

[[ -r "$PROJECT_DIR/LICENSE" ]] || { echo "缺少项目许可证" >&2; exit 1; }
for name in app_manager.py "${FILES[@]}"; do
    if [[ ! -f "$SOURCE_DIR/$name" || ! -r "$SOURCE_DIR/$name" ]]; then
        echo "安装文件缺失或不可读：$name" >&2
        exit 1
    fi
done
if [[ -L "$INSTALL_DIR" ]]; then
    echo "安装路径是符号链接，已保留：$INSTALL_DIR" >&2
    exit 1
fi

# 可选的用户级 Xvfb 随管家卸载，不更改系统软件包。优先使用发行版已安装的版本。
if [[ ${1:-} == --with-background && ( ! -x /usr/bin/Xvfb || ! -x /usr/bin/xvfb-run ) ]]; then
    RUNTIME="$INSTALL_DIR/xvfb"
    [[ ! -L "$RUNTIME" ]] || { echo "不向符号链接安装后台组件" >&2; exit 1; }
    (
        staging="$(mktemp -d)"
        trap 'rm -rf -- "$staging"' EXIT
        cd "$staging"
        apt-get download xvfb
        dpkg-deb -x ./xvfb_*.deb runtime
        runtime/usr/bin/Xvfb -help >/dev/null 2>&1
        mkdir -p "$RUNTIME"
        for tool in Xvfb xvfb-run; do
            install -m 755 -T "runtime/usr/bin/$tool" "$RUNTIME/$tool"
        done
        install -m 644 -T runtime/usr/share/doc/xvfb/copyright "$RUNTIME/copyright"
        dpkg-deb -f ./xvfb_*.deb Version > version
        install -m 644 -T version "$RUNTIME/version"
    )
fi

# 同时处理 Exec 引号及桌面文件的转义。简单路径沿用旧格式，保留已有快捷方式。
EXEC_LINE=$(/usr/bin/python3 - "$TARGET_DIR/app_manager.py" <<'PY'
import re
import sys
from gi.repository import GLib

path = sys.argv[1].replace("%", "%%")
if not re.fullmatch(r"[\w./+-]+", path):
    path = '"' + re.sub(r'([\\"$`])', r'\\\1', path) + '"'
key = GLib.KeyFile()
key.set_string("Desktop Entry", "Exec", "/usr/bin/python3 " + path)
print(key.get_value("Desktop Entry", "Exec"))
PY
)

mkdir -p "$DESKTOP_DIR" "$INSTALL_DIR" "$ICON_THEME/scalable/apps"
LAUNCHER="$(mktemp "$DESKTOP_DIR/.ubuntu-app-manager.XXXXXXXX")"
HANDLER="$(mktemp "$DESKTOP_DIR/.ubuntu-app-manager-deb.XXXXXXXX")"
trap 'rm -f -- "$LAUNCHER" "$HANDLER"' EXIT
cat > "$LAUNCHER" <<EOF
[Desktop Entry]
Type=Application
Name=应用管家
GenericName=软件管家
Comment=管理自己安装的应用、系统工具和命令行工具
Keywords=软件管家;应用管理;软件管理;桌面快捷方式;卸载;应用更新;更新软件;安装 DEB;命令行工具;CLI;App Manager;Ubuntu;
Exec=$EXEC_LINE
Icon=ubuntu-app-manager
Terminal=false
Categories=System;
StartupNotify=true
StartupWMClass=ubuntu-app-manager
EOF
# 使用系统的 DEB 别名，让 GNOME 列出“打开方式”，并保留原启动命令及本机 xdg-mime 的默认回退。
cat > "$HANDLER" <<EOF
[Desktop Entry]
Type=Application
Name=应用管家（安装 DEB）
NoDisplay=true
Exec=$EXEC_LINE %F
Icon=ubuntu-app-manager
Terminal=false
MimeType=application/x-deb;
StartupWMClass=ubuntu-app-manager
EOF
if [[ ${1:-} == --stage-deb ]]; then
    install -Dm 644 -T "$PROJECT_DIR/LICENSE" "$DATA_DIR/doc/ubuntu-app-manager/copyright"
else
    install -m 644 -T "$PROJECT_DIR/LICENSE" "$INSTALL_DIR/LICENSE"
fi
install -m 755 -T "$SOURCE_DIR/app_manager.py" "$INSTALL_DIR/app_manager.py"
for name in "${FILES[@]}"; do
    install -m 644 -T "$SOURCE_DIR/$name" "$INSTALL_DIR/$name"
done
install -m 644 -T "$SOURCE_DIR/ubuntu-app-manager.svg" "$ICON_THEME/scalable/apps/ubuntu-app-manager.svg"
if [[ ${1:-} != --stage-deb ]] && command -v gtk-update-icon-cache >/dev/null; then
    gtk-update-icon-cache --quiet --force --ignore-theme-index "$ICON_THEME" || echo "图标缓存刷新失败，请重新登录后查看。" >&2
fi
chmod 644 "$LAUNCHER" "$HANDLER"
mv -fT -- "$LAUNCHER" "$DESKTOP_DIR/ubuntu-app-manager.desktop"
mv -fT -- "$HANDLER" "$DESKTOP_DIR/ubuntu-app-manager-deb.desktop"
if [[ ${1:-} == --stage-deb ]]; then
    exit 0
fi
if command -v update-desktop-database >/dev/null; then
    update-desktop-database -q "$DESKTOP_DIR" || echo "文件关联缓存刷新失败，请重新登录后查看。" >&2
fi
echo "已安装。可以在应用菜单中搜索“应用管家”，或运行："
echo "  $INSTALL_DIR/app_manager.py"
