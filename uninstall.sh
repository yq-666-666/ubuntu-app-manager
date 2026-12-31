#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${XDG_DATA_HOME:-${HOME:?}/.local/share}"
[[ $DATA_DIR = /* ]] || { echo "用户数据目录必须是绝对路径" >&2; exit 1; }
INSTALL_DIR="$DATA_DIR/ubuntu-app-manager"
ICON_THEME="$DATA_DIR/icons/hicolor"

# 只移除本程序安装的文件。保留其他文件、用户数据和手动添加的快捷方式。
if [[ -L "$INSTALL_DIR" ]]; then
    echo "安装路径是符号链接，已保留：$INSTALL_DIR" >&2
    exit 1
fi
rm -f -- "$DATA_DIR"/applications/{ubuntu-app-manager,ubuntu-app-manager-deb}.desktop \
    "$ICON_THEME/scalable/apps/ubuntu-app-manager.svg" \
    "$INSTALL_DIR"/{app_manager.py,app_info.py,self_update.py,catalog.py,cli_files.py,cli_npm.py,cli_tools.py,operations.py,running_apps.py,local_apps.py,steam_cleanup.py,storage_rules.py,storage_scan.py,storage_charts.py,storage_view.py,browser_window.py,background_browser.py,web_uninstall.py,ui_widgets.py,update_model.py,apt_updates.py,store_updates.py,release_http.py,release_sources.py,release_providers.py,release_vendors.py,release_updates.py,release_view.py,updates.py,update_view.py,deb_install.py,deb_view.py,style.css,ubuntu-app-manager.svg,LICENSE,app.log}
if [[ -d "$INSTALL_DIR/xvfb" && ! -L "$INSTALL_DIR/xvfb" ]]; then
    rm -f -- "$INSTALL_DIR"/xvfb/{Xvfb,xvfb-run,copyright,version}
    rmdir --ignore-fail-on-non-empty "$INSTALL_DIR/xvfb"
fi
if [[ -d "$INSTALL_DIR/__pycache__" && ! -L "$INSTALL_DIR/__pycache__" ]]; then
    rm -f -- "$INSTALL_DIR"/__pycache__/{app_manager,app_info,self_update,catalog,cli_files,cli_npm,cli_tools,operations,running_apps,local_apps,steam_cleanup,storage_rules,storage_scan,storage_charts,storage_view,browser_window,background_browser,web_uninstall,ui_widgets,update_model,apt_updates,store_updates,release_http,release_sources,release_providers,release_vendors,release_updates,release_view,updates,update_view,deb_install,deb_view}.cpython-*.pyc
    rmdir --ignore-fail-on-non-empty "$INSTALL_DIR/__pycache__"
fi
if [[ -d "$INSTALL_DIR" ]]; then
    rmdir --ignore-fail-on-non-empty "$INSTALL_DIR"
fi
if [[ -d "$ICON_THEME" ]] && command -v gtk-update-icon-cache >/dev/null; then
    gtk-update-icon-cache --quiet --force --ignore-theme-index "$ICON_THEME" || echo "图标缓存刷新失败，请重新登录后查看。" >&2
fi
if [[ -d "$DATA_DIR/applications" ]] && command -v update-desktop-database >/dev/null; then
    update-desktop-database -q "$DATA_DIR/applications" || echo "文件关联缓存刷新失败，请重新登录后查看。" >&2
fi
echo "已移除应用管家。"
