#!/usr/bin/env python3
"""豆包语音输入 —— 屏幕底部悬浮指示器。

设计：
  * 几乎贴底：一条干净的细长胶囊，离屏幕底边只留一点缝
  * 深色渐变 + 顶部细反光，不做黏糊的胶质效果
  * 不用数字计时：右侧一颗很小的状态灯，听写时呼吸、润色时转圈、
    完成打勾、出错感叹号
  * 多屏：跟随鼠标所在的显示器
  * HiDPI：按显示器物理 DPI 缩放凝胶、波形、圆角

走 XWayland（GDK_BACKEND=x11），因为 Wayland 客户端不能自己决定窗口位置。
"""

from __future__ import annotations

import fcntl
import math
import os
import socket
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

import cairo  # noqa: E402

SOCKET_PATH = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "doubao-voice.sock")


def acquire_single_instance() -> int:
    """同一条会话只允许一个指示器。

    自启的 .desktop 和 systemd service 任何一方残留都会拉起第二份，
    两份窗口叠在一起看不见，但会重复画 30fps、各自占 ~57MB，还会
    让 daemon 多一个观察端。用 flock 兜底，谁先到谁留下。
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
    path = os.path.join(runtime, f"doubao-indicator-{os.getuid()}.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SystemExit(0) from None
    return fd


# 下面都是 96 DPI 下的逻辑尺寸，实际渲染时统一乘 scale。
POD_W = 124.0
POD_H = 27.0
LIFT = 2.0  # 离屏幕底边只留一点缝
RADIUS = POD_H / 2.0
PAD_SIDE = 18.0
PAD_TOP = 14.0
WINDOW_W = POD_W + PAD_SIDE * 2
WINDOW_H = PAD_TOP + POD_H + LIFT

BARS = 26
BASE_BAR_W = 1.3
BASE_BAR_GAP = 2.008
BASE_MIN_HALF = 0.75
BASE_LED = 4.2


def monitor_scale(monitor) -> float:
    """按物理 DPI 估算缩放。X11 下 scale_factor 恒为 1，只能自己算。"""
    try:
        geo = monitor.get_geometry()
        width_mm = monitor.get_width_mm()
        dpi = geo.width / (width_mm / 25.4) if width_mm else 96.0
    except Exception:  # noqa: BLE001
        dpi = 96.0
    scale = max(dpi / 96.0, float(monitor.get_scale_factor() or 1))
    return max(1.0, min(3.0, scale))


def pointer_monitor(display):
    """鼠标所在的显示器；拿不到就退回主屏。"""
    try:
        seat = display.get_default_seat()
        pointer = seat.get_pointer() if seat else None
        if pointer is not None:
            _screen, x, y = pointer.get_position()
            monitor = display.get_monitor(display.get_monitor_at_point(x, y))
            if monitor is not None:
                return monitor
    except Exception:  # noqa: BLE001
        pass
    return display.get_primary_monitor() or display.get_monitor(0)


def rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    """cairo 没有圆角矩形，手画一个。r 会自动收进 w/h 范围内。"""
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()


class Pod(Gtk.DrawingArea):
    """一条干净的细长胶囊：圆头波形 + 右侧小状态灯。"""

    def __init__(self) -> None:
        super().__init__()
        self.scale = 1.0
        self.level = 0.0
        self.shown = 0.0
        self.active = False
        self.mode = "idle"
        self.clock = 0.0
        self.provider = Gtk.CssProvider()
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen, self.provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            self.provider.load_from_data(
                b"window, .background { background-color: transparent; }"
            )
        self.configure(1.0)

    def configure(self, scale: float) -> None:
        self.scale = scale
        self.set_size_request(int(WINDOW_W * scale), int(WINDOW_H * scale))
        self.queue_draw()

    def set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode = mode
            self.clock = 0.0
            self.queue_draw()

    def tick(self, dt: float) -> None:
        target = min(1.0, max(0.0, self.level / 100.0)) if self.active else 0.0
        rate = 0.34 if target > self.shown else 0.14
        self.shown += (target - self.shown) * rate
        self.clock += min(dt, 0.1)
        self.queue_draw()

    @staticmethod
    def _ellipse_shadow(cr: cairo.Context, cx: float, cy: float,
                        rx: float, ry: float, alpha: float) -> None:
        if rx <= 0 or ry <= 0:
            return
        cr.save()
        cr.translate(cx, cy)
        cr.scale(1.0, ry / rx)
        gradient = cairo.RadialGradient(0, 0, 0, 0, 0, rx)
        gradient.add_color_stop_rgba(0.0, 0, 0, 0, alpha)
        gradient.add_color_stop_rgba(0.55, 0, 0, 0, alpha * 0.55)
        gradient.add_color_stop_rgba(1.0, 0, 0, 0, 0)
        cr.set_source(gradient)
        cr.arc(0, 0, rx, 0, math.tau)
        cr.fill()
        cr.restore()

    def do_draw(self, cr: cairo.Context) -> bool:  # noqa: N802
        width = self.get_allocated_width()
        height = self.get_allocated_height()
        s = self.scale
        ox = (width - WINDOW_W * s) / 2.0
        oy = (height - WINDOW_H * s) / 2.0
        left = ox + PAD_SIDE * s
        top = oy + PAD_TOP * s
        pod_w = POD_W * s
        pod_h = POD_H * s
        cx = left + pod_w / 2.0
        cy = top + pod_h / 2.0
        bottom = top + pod_h
        radius = RADIUS * s

        # 贴着底边的一道软影
        self._ellipse_shadow(cr, cx, bottom + 2.0 * s,
                             pod_w * 0.52, 4.8 * s, 0.30)

        cr.save()
        rounded_rect(cr, left, top, pod_w, pod_h, radius)
        cr.clip()

        body = cairo.LinearGradient(0, top, 0, bottom)
        body.add_color_stop_rgba(0.00, 0.13, 0.145, 0.19, 0.96)
        body.add_color_stop_rgba(0.55, 0.075, 0.085, 0.12, 0.96)
        body.add_color_stop_rgba(1.00, 0.040, 0.045, 0.065, 0.97)
        cr.set_source(body)
        cr.paint()

        # 顶部一条很细的反光，不做胶质高光
        sheen = cairo.LinearGradient(0, top, 0, top + pod_h * 0.45)
        sheen.add_color_stop_rgba(0.0, 1, 1, 1, 0.10)
        sheen.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
        cr.set_source(sheen)
        cr.rectangle(left, top, pod_w, pod_h * 0.45)
        cr.fill()

        # 底部压暗，胶囊有一点体积感
        inner = cairo.LinearGradient(0, bottom - pod_h * 0.35, 0, bottom)
        inner.add_color_stop_rgba(0.0, 0, 0, 0, 0)
        inner.add_color_stop_rgba(1.0, 0, 0, 0, 0.22)
        cr.set_source(inner)
        cr.rectangle(left, bottom - pod_h * 0.35, pod_w, pod_h * 0.35)
        cr.fill()

        self._draw_wave(cr, left, top, pod_w, pod_h)
        self._draw_led(cr, left + pod_w - 13.0 * s, cy)
        cr.restore()

        rounded_rect(cr, left, top, pod_w, pod_h, radius)
        cr.set_source_rgba(1, 1, 1, 0.10)
        cr.set_line_width(max(1.0, 1.0 * s))
        cr.stroke()
        return False

    def _draw_wave(self, cr: cairo.Context, left: float, top: float,
                   pod_w: float, pod_h: float) -> None:
        s = self.scale
        wave_left = left + 12.0 * s
        wave_w = pod_w - 12.0 * s - 26.0 * s
        mid = top + pod_h / 2.0
        step = wave_w / BARS
        center = (BARS - 1) / 2.0
        energy = min(1.0, self.shown * 1.12)
        max_half = pod_h * 0.34
        min_half = BASE_MIN_HALF * s

        gradient = cairo.LinearGradient(wave_left, 0, wave_left + wave_w, 0)
        fade = 0.70 if self.mode in ("preparing", "working", "done", "error") else 1.0
        gradient.add_color_stop_rgba(0.00, 0.36, 0.64, 1.00, 0.00)
        gradient.add_color_stop_rgba(0.12, 0.36, 0.64, 1.00, 0.92 * fade)
        gradient.add_color_stop_rgba(0.45, 0.54, 0.54, 1.00, 0.98 * fade)
        gradient.add_color_stop_rgba(0.78, 0.72, 0.46, 1.00, 0.94 * fade)
        gradient.add_color_stop_rgba(0.92, 0.82, 0.42, 1.00, 0.55 * fade)
        gradient.add_color_stop_rgba(1.00, 0.84, 0.40, 1.00, 0.00)
        cr.set_source(gradient)

        for index in range(BARS):
            phase = index * 0.62
            wobble = 0.70 + 0.30 * math.sin(self.clock * 2.7 + phase)
            wobble *= 0.84 + 0.16 * math.sin(self.clock * 4.9 + phase * 1.7)
            envelope = 0.58 + 0.42 * (1.0 - abs(index - center) / center) ** 0.8
            half = min_half + (max_half - min_half) * energy * wobble * envelope
            x = wave_left + index * step + (step - BASE_BAR_W * s) / 2.0
            rounded_rect(cr, x, mid - half, BASE_BAR_W * s, half * 2.0,
                         BASE_BAR_W * s / 2.0)
        cr.fill()

    def _draw_led(self, cr: cairo.Context, cx: float, cy: float) -> None:
        s = self.scale
        mode = self.mode
        if mode == "idle":
            return
        if mode == "listening":
            pulse = 0.5 + 0.5 * math.sin(self.clock * 3.1)
            cr.set_source_rgba(1.00, 0.45, 0.55, 0.10 + 0.10 * pulse)
            cr.arc(cx, cy, (BASE_LED + 1.6 * pulse) * s, 0, math.tau)
            cr.fill()
            cr.set_source_rgba(1.00, 0.48, 0.58, 0.72 + 0.28 * pulse)
            cr.arc(cx, cy, 1.9 * s, 0, math.tau)
            cr.fill()
        elif mode == "preparing":
            cr.set_line_width(1.5 * s)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_source_rgba(1, 1, 1, 0.08)
            cr.arc(cx, cy, 3.4 * s, 0, math.tau)
            cr.stroke()
            start = self.clock * 3.6
            cr.set_source_rgba(0.62, 0.70, 0.92, 0.78)
            cr.arc(cx, cy, 3.4 * s, start, start + 3.4)
            cr.stroke()
        elif mode == "working":
            cr.set_line_width(1.6 * s)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_source_rgba(1, 1, 1, 0.12)
            cr.arc(cx, cy, 3.6 * s, 0, math.tau)
            cr.stroke()
            start = self.clock * 4.4
            cr.set_source_rgba(0.68, 0.74, 1.00, 0.95)
            cr.arc(cx, cy, 3.6 * s, start, start + 3.9)
            cr.stroke()
        elif mode == "done":
            cr.set_source_rgba(0.35, 0.86, 0.55, 0.13)
            cr.arc(cx, cy, 5.0 * s, 0, math.tau)
            cr.fill()
            cr.set_line_width(1.8 * s)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_source_rgba(0.42, 0.90, 0.60, 1.0)
            cr.move_to(cx - 3.0 * s, cy + 0.1 * s)
            cr.line_to(cx - 0.8 * s, cy + 2.2 * s)
            cr.line_to(cx + 3.2 * s, cy - 2.5 * s)
            cr.stroke()
        elif mode == "error":
            cr.set_source_rgba(0.98, 0.72, 0.28, 0.96)
            cr.arc(cx, cy, 4.0 * s, 0, math.tau)
            cr.fill()
            cr.set_source_rgba(0.10, 0.11, 0.15, 1.0)
            cr.set_line_width(1.5 * s)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.move_to(cx, cy - 2.0 * s)
            cr.line_to(cx, cy + 0.7 * s)
            cr.stroke()
            cr.arc(cx, cy + 2.2 * s, 0.7 * s, 0, math.tau)
            cr.fill()


class Indicator(Gtk.Window):
    def __init__(self) -> None:
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.set_title("doubao-voice")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_app_paintable(True)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)

        self.screen = self.get_screen()
        visual = self.screen.get_rgba_visual() if self.screen else None
        if visual is not None:
            self.set_visual(visual)

        self.pod = Pod()
        self.add(self.pod)

        self.state = "idle"
        self.level = 0.0
        self.scale = 1.0
        self.last_tick = time.monotonic()

        self.apply_scale(1.0)
        self.connect("realize", self.on_realize)
        self.connect("size-allocate", self.on_size_allocate)
        GLib.timeout_add(33, self.tick)

    # ---------- 尺寸 ----------
    def apply_scale(self, scale: float) -> None:
        self.scale = scale
        self.pod.configure(scale)

    # ---------- 定位 ----------
    def on_realize(self, *_args) -> None:
        gdk_window = self.get_window()
        if gdk_window is not None:
            # 鼠标穿透；透明边距也不会挡住桌面
            gdk_window.input_shape_combine_region(cairo.Region(), 0, 0)

    def on_size_allocate(self, _widget, allocation) -> None:
        """窗口尺寸真正落定后再居中；缩放切换时 get_size() 可能还是旧值。"""
        if self.state != "idle":
            self.place(allocation.width, allocation.height)

    def place(self, width: int | None = None, height: int | None = None) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        monitor = pointer_monitor(display)
        if monitor is None:
            return
        geo = monitor.get_geometry()
        if width is None or height is None:
            width, height = self.get_size()
        # 窗口底边贴着屏幕底边；凝胶自身还留了 POD_GAP 的缝
        self.move(geo.x + (geo.width - width) // 2, geo.y + geo.height - height)

    def refresh_geometry(self) -> None:
        """按当前显示器重算缩放，然后再摆位置。"""
        display = Gdk.Display.get_default()
        if display is None:
            return
        monitor = pointer_monitor(display)
        if monitor is None:
            return
        scale = monitor_scale(monitor)
        if abs(scale - self.scale) > 0.05:
            self.apply_scale(scale)
            self.resize(1, 1)  # 让 GTK 重新算自然尺寸
            GLib.idle_add(self.place_after_layout)
            return
        self.place()

    def place_after_layout(self) -> bool:
        self.place()
        return False

    def tick(self) -> bool:
        now = time.monotonic()
        dt = now - self.last_tick
        self.last_tick = now
        self.pod.tick(dt)
        return True

    # ---------- 状态 ----------
    def show_preparing(self) -> None:
        """等蓝牙耳机麦启动：先亮一个“准备中”的转圈，别让用户对着静音说话。"""
        self.state = "preparing"
        self.pod.active = False
        self.pod.set_mode("preparing")
        self.show_all()
        self.refresh_geometry()
        GLib.idle_add(self.place_after_layout)

    def show_listening(self) -> None:
        self.state = "listening"
        self.pod.active = True
        self.pod.level = 0.0
        self.pod.shown = 0.0
        self.pod.set_mode("listening")
        self.show_all()
        self.refresh_geometry()
        GLib.idle_add(self.place_after_layout)

    def show_working(self) -> None:
        """识别完成、模型润色中。"""
        self.state = "working"
        self.pod.active = False
        self.pod.set_mode("working")
        self.show_all()

    def show_done(self) -> None:
        self.state = "done"
        self.pod.active = False
        self.pod.set_mode("done")
        self.show_all()
        GLib.timeout_add(1100, self.hide_soon)

    def show_error(self, message: str) -> None:
        self.state = "error"
        self.pod.active = False
        self.pod.set_mode("error")
        self.show_all()
        GLib.timeout_add(2400, self.hide_soon)

    def hide_soon(self) -> bool:
        if self.state in ("done", "error"):
            self.state = "idle"
            self.pod.set_mode("idle")
            self.hide()
        return False

    # ---------- 消息 ----------
    def on_line(self, line: str) -> None:
        if not line:
            return
        tag, _, body = line.partition(" ")
        if tag == "R":
            self.show_preparing()
        elif tag == "S":
            self.show_listening()
        elif tag == "L":
            try:
                self.level = float(body)
            except ValueError:
                pass
            self.pod.level = self.level
        elif tag == "W":
            self.show_working()
        elif tag == "F":
            self.show_done()
        elif tag == "E":
            self.show_error(body)



class Reader(threading.Thread):
    """后台读 socket，断线自动重连。"""

    def __init__(self, callback) -> None:
        super().__init__(daemon=True)
        self.callback = callback

    def run(self) -> None:
        while True:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(SOCKET_PATH)
                sock.sendall(b"WATCH\n")
                buf = b""
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    buf += data
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        GLib.idle_add(self.callback, line.decode(errors="ignore"))
            except Exception:  # noqa: BLE001
                time.sleep(1)


def start_demo(indicator: "Indicator") -> None:
    import random

    step = {"n": 0}

    def tick() -> bool:
        step["n"] += 1
        n = step["n"]
        if n == 1:
            indicator.on_line("S")
        elif n < 55:
            indicator.on_line(f"L {random.randint(5, 95)}")
        elif n == 55:
            indicator.on_line("W")
        elif n == 75:
            indicator.on_line("F")
        return True

    GLib.timeout_add(100, tick)


def main() -> None:
    lock_fd = None
    if "--demo" not in sys.argv:
        lock_fd = acquire_single_instance()  # noqa: F841  进程存活期间一直持有
    indicator = Indicator()
    indicator.set_position(Gtk.WindowPosition.NONE)
    indicator.show_all()
    indicator.hide()

    if "--demo" in sys.argv:
        start_demo(indicator)
    else:
        Reader(indicator.on_line).start()

    import signal

    signal.signal(signal.SIGINT, lambda *_: Gtk.main_quit())
    signal.signal(signal.SIGTERM, lambda *_: Gtk.main_quit())
    Gtk.main()


if __name__ == "__main__":
    main()
