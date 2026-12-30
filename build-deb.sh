#!/usr/bin/env bash
# 只暂存 install.sh 选定的程序文件。不复制本机用户安装目录和设置。
set -euo pipefail
umask 022
if (( $# > 1 )); then
    echo "用法：./build-deb.sh [输出目录]" >&2
    exit 2
fi
source_dir="$(dirname -- "$(readlink -f -- "$0")")"
out="${1:-$source_dir/dist}"
read -r version homepage < <(/usr/bin/python3 -I "$source_dir/src/app_info.py")
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
release="$version-1"
filename="ubuntu-app-manager_${release}_all.deb"
mkdir -p -- "$out"
out="$(realpath -- "$out")"
if [[ -z ${SOURCE_DATE_EPOCH:-} && -e "$source_dir/.git" ]] && command -v git >/dev/null; then
    SOURCE_DATE_EPOCH="$(git -C "$source_dir" log -1 --format=%ct 2>/dev/null || true)"
    if [[ -n $SOURCE_DATE_EPOCH ]]; then export SOURCE_DATE_EPOCH; else unset SOURCE_DATE_EPOCH; fi
fi
work="$(mktemp -d -- "$out/.staging-XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
root="$work/root"
mkdir -p "$root/DEBIAN" "$work/home"
HOME="$work/home" XDG_DATA_HOME="$root/usr/share" "$source_dir/install.sh" --stage-deb
if command -v desktop-file-validate >/dev/null; then
    desktop-file-validate "$root/usr/share/applications/"*.desktop
fi
(
    cd "$root"
    find usr -type f -print0 | LC_ALL=C sort -z | xargs -0 md5sum > DEBIAN/md5sums
)
size="$(du -sk --apparent-size "$root/usr" | cut -f1)"
cat > "$root/DEBIAN/control" <<EOF
Package: ubuntu-app-manager
Version: $release
Section: utils
Priority: optional
Architecture: all
Maintainer: yq-666-666 <238278583+yq-666-666@users.noreply.github.com>
Homepage: $homepage
Installed-Size: $size
Depends: python3 (>= 3.10), python3-gi, python3-apt, gir1.2-gtk-4.0 (>= 4.6), apt, pkexec | policykit-1, ca-certificates
Recommends: desktop-file-utils, xdg-utils, gvfs, bubblewrap, xvfb, xauth, x11-utils, libx11-6, gir1.2-atspi-2.0
Description: 应用管家 - Ubuntu 桌面应用和命令行工具管理
 Browse installed apps, separate desktop defaults from user additions,
 manage shortcuts, and review updates and local DEB packages in GTK 4.
EOF
if [[ -n ${SOURCE_DATE_EPOCH:-} ]]; then
    find "$root" -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
fi
dpkg-deb -Zxz --root-owner-group --build "$root" "$work/$filename" >/dev/null
(cd "$work" && sha256sum "$filename" > "$filename.sha256")
mv -fT -- "$work/$filename" "$out/$filename"
mv -fT -- "$work/$filename.sha256" "$out/$filename.sha256"
printf '已生成 %s\n' "$out/$filename"
