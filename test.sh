#!/usr/bin/env bash
# Run the GUI tests in a disposable user session, with no real desktop or preferences.
set -euo pipefail
cd "$(dirname -- "$(readlink -f -- "$0")")"
if ! command -v xvfb-run >/dev/null && [[ -x "$HOME/.local/share/ubuntu-app-manager/xvfb/xvfb-run" ]]; then
    export PATH="$HOME/.local/share/ubuntu-app-manager/xvfb:$PATH"
fi
for tool in xvfb-run Xvfb xauth; do
    command -v "$tool" >/dev/null || { echo "Missing $tool. See CONTRIBUTING.md." >&2; exit 1; }
done
home="$(mktemp -d)"
trap 'rm -rf -- "$home"' EXIT
env -i HOME="$home" PATH="$PATH" LC_ALL=C.UTF-8 XDG_RUNTIME_DIR="$home" \
    GTK_A11Y=none GDK_BACKEND=x11 GSK_RENDERER=cairo GSETTINGS_BACKEND=memory \
    GIO_USE_VFS=local DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null \
    xvfb-run -a -s '-screen 0 1440x960x24 -nolisten tcp' \
    /usr/bin/python3 -Bs -m unittest -v "$@"
