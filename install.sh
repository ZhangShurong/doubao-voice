#!/usr/bin/env bash
# doubao-voice 安装脚本。
#
# 全部装到用户目录，不需要 root：
#   ~/.local/lib/doubao-voice/        守护进程 + 指示器 + fcitx5 插件
#   ~/.local/share/fcitx5/addon/      插件描述
#   ~/.config/systemd/user/           守护进程 + 指示器服务
#
# 若系统没有 fcitx5-devel，会自动下载 rpm 并解包出头文件来编译，不需要 sudo。

set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${HOME}/.local"
LIBDIR="${PREFIX}/lib/doubao-voice"
APPDIR="${PREFIX}/share/fcitx5/addon"
UNITDIR="${HOME}/.config/systemd/user"
AUTOSTART="${HOME}/.config/autostart"
CONFDIR="${HOME}/.config/doubao-voice"
BUILD="${SRC_DIR}/addon/build"

info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }

# ---------- 1. 头文件 ----------
FCITX_DEV_ROOT=""
if [ -d /usr/include/Fcitx5/Core/fcitx ]; then
    info "使用系统 fcitx5 头文件"
else
    info "系统没有 fcitx5-devel，下载 rpm 解包（不需要 root）"
    DEPS="${SRC_DIR}/.deps"
    mkdir -p "${DEPS}"
    if ! ls "${DEPS}"/*.rpm >/dev/null 2>&1; then
        (cd "${DEPS}" && dnf download --resolve --destdir . fcitx5-devel >/dev/null)
    fi
    RPM=$(ls "${DEPS}"/fcitx5-devel-*.x86_64.rpm | head -1)
    mkdir -p "${DEPS}/root"
    (cd "${DEPS}" && rpm2cpio "${RPM}" | cpio -idm --quiet -D root)
    for f in /usr/lib64/libFcitx5*.so*; do
        ln -sf "${f}" "${DEPS}/root/usr/lib64/$(basename "${f}")"
    done
    FCITX_DEV_ROOT="${DEPS}/root/usr"
fi

# ---------- 2. 编译插件 ----------
info "编译 fcitx5 插件"
cmake -S "${SRC_DIR}/addon" -B "${BUILD}" \
    -DFCITX5_DEV_ROOT="${FCITX_DEV_ROOT}" \
    -DVOXD_PATH="${LIBDIR}/voxd.py" >/dev/null
cmake --build "${BUILD}" -j"$(nproc)" >/dev/null

# ---------- 3. 安装文件 ----------
info "安装到 ${LIBDIR}"
install -d "${LIBDIR}" "${APPDIR}" "${UNITDIR}" "${CONFDIR}"
install -m 0644 "${SRC_DIR}/daemon/volc_asr.py" "${LIBDIR}/volc_asr.py"
install -m 0644 "${SRC_DIR}/daemon/refine.py" "${LIBDIR}/refine.py"
install -m 0755 "${SRC_DIR}/daemon/voxd.py" "${LIBDIR}/voxd.py"
install -m 0755 "${SRC_DIR}/daemon/indicator.py" "${LIBDIR}/indicator.py"
install -m 0755 "${BUILD}/libdoubao-voice.so" "${LIBDIR}/libdoubao-voice.so"

# 插件描述：Library 要写绝对路径且不带 .so 后缀
sed "s|^Library=.*|Library=${LIBDIR}/libdoubao-voice|" \
    "${SRC_DIR}/addon/conf/doubao-voice.conf" > "${APPDIR}/doubao-voice.conf"

# ---------- 4. 配置 ----------
if [ ! -f "${CONFDIR}/config.ini" ]; then
    cp "${SRC_DIR}/config.example.ini" "${CONFDIR}/config.ini"
    info "写入默认配置 ${CONFDIR}/config.ini"
fi
if [ ! -f "${CONFDIR}/key" ]; then
    echo "Super_R" > "${CONFDIR}/key"
fi
if [ ! -f "${CONFDIR}/words.txt" ]; then
    cat > "${CONFDIR}/words.txt" <<'EOF'
# 个性化热词，一行一个（专有名词、人名、术语）；越靠前优先级越高
EOF
fi
if [ ! -f "${CONFDIR}/corrections.txt" ]; then
    cat > "${CONFDIR}/corrections.txt" <<'EOF'
# 纠错映射，一行一条：错词=正词
# 例：刘诗润色=流式润色
EOF
fi

# ---------- 5. systemd 服务 ----------
cat > "${UNITDIR}/doubao-voice.service" <<EOF
[Unit]
Description=Doubao voice input daemon
After=pipewire.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${LIBDIR}/voxd.py
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
EOF

# ---------- 6. 指示器（systemd 服务；走 XWayland 才能绝对定位）----------
# 不再往 ~/.config/autostart 里放 .desktop：KDE 的 systemd 自启生成器连
# doubao-indicator.desktop.disabled 都会拉起，和 service 叠出两个窗口。
cat > "${UNITDIR}/doubao-indicator.service" <<EOF
[Unit]
Description=Doubao voice floating indicator
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
Environment=GDK_BACKEND=x11
ExecStart=/usr/bin/python3 ${LIBDIR}/indicator.py
Restart=always
RestartSec=2

[Install]
WantedBy=graphical-session.target
EOF

# 清掉旧版留下的自启文件（包括改名成 .disabled 的）
rm -f "${AUTOSTART}/doubao-indicator.desktop" "${AUTOSTART}/doubao-indicator.desktop.disabled"

systemctl --user daemon-reload
systemctl --user enable doubao-voice.service
systemctl --user restart doubao-voice.service
systemctl --user enable doubao-indicator.service
systemctl --user restart doubao-indicator.service

# ---------- 7. 提示 ----------
info "完成"
cat <<EOF

已安装：
  插件      ${LIBDIR}/libdoubao-voice.so
  服务      doubao-voice.service（已启动）
  指示器    doubao-indicator.service（已启动）

还需要一步才算生效：
  注销重新登录 KDE，让 fcitx5 重新加载插件二进制。
  不要直接执行 fcitx5-remote -e; setsid fcitx5 -d：
  在 KDE Wayland 下这会绕过 fcitx5-wayland-launcher，丢掉 KWin 的
  原生输入法连接，Rime 等输入法会无法接收按键，只能注销重登恢复。

改配置后重启服务即可，不用动插件：
      systemctl --user restart doubao-voice

EOF
