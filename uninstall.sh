#!/usr/bin/env bash
# 卸载 doubao-voice 装进用户目录的所有东西。

set -euo pipefail

LIBDIR="${HOME}/.local/lib/doubao-voice"
APPDIR="${HOME}/.local/share/fcitx5/addon"
UNITDIR="${HOME}/.config/systemd/user"
AUTOSTART="${HOME}/.config/autostart"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

systemctl --user disable --now doubao-voice.service 2>/dev/null || true
systemctl --user disable --now doubao-indicator.service 2>/dev/null || true
rm -f "${UNITDIR}/doubao-voice.service" "${UNITDIR}/doubao-indicator.service"
systemctl --user daemon-reload 2>/dev/null || true

rm -f "${AUTOSTART}/doubao-indicator.desktop" "${AUTOSTART}/doubao-indicator.desktop.disabled"
rm -f "${APPDIR}/doubao-voice.conf"
rm -rf "${LIBDIR}"

info "已卸载"
cat <<'EOF'
配置目录 ~/.config/doubao-voice 保留着（含触发键和 config.ini），
不想要可以 rm -rf ~/.config/doubao-voice。

插件卸载需要重启 fcitx5 才彻底生效（注销重登即可）。
EOF
