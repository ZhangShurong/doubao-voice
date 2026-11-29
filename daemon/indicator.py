#!/usr/bin/env python3
"""豆包语音输入 —— 屏幕底部悬浮指示器。

极简设计：只显示一条细密的实时波形 + 一个很淡的计时，不显示识别文字。
走 XWayland（GDK_BACKEND=x11），因为 Wayland 客户端不能自己决定窗口位置。
"""

from __future__ import annotations

import os
import math
import random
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

BARS = 64
BAR_W = 2.0
BAR_GAP = 2.0
MIN_H = 2.0

CSS = b"""
.pill {
    background-color: rgba(16, 18, 24, 0.92);
    border-radius: 18px 18px 0 0;
    border: 1px solid rgba(255, 255, 255, 0.06);
}
.timer { color: #6f7889; font-size: 12px; }
"""


class Waveform(Gtk.DrawingArea):
    """原地上下跳动的电平条：位置固定，只有高度在变。"""

    def __init__(self) -> None:
        super().__init__()
        self.set_size_request(int(BARS * (BAR_W + BAR_GAP)), 30)
        self.level = 0.0
        self.shown = 0.0
        self.active = False
        self.clock = 0.0

    def tick(self) -> None:
        target = self.level / 100.0 if self.active else 0.0
        self.shown += (target - self.shown) * 0.22
        self.clock += 0.16
        self.queue_draw()

    def do_draw(self, cr: cairo.Context) -> bool:
        width = self.get_allocated_width()
        height = self.get_allocated_height()
        mid = height / 2.0
        usable = width / BARS

        gradient = cairo.LinearGradient(0, 0, width, 0)
        gradient.add_color_stop_rgba(0.0, 0.31, 0.66, 1.0, 0.95)
        gradient.add_color_stop_rgba(0.5, 0.55, 0.55, 1.0, 0.95)
        gradient.add_color_stop_rgba(1.0, 0.70, 0.45, 1.0, 0.95)
        cr.set_source(gradient)

        for index in range(BARS):
            phase = index * 0.52
            # 两个不同频率的正弦叠加，避免整排一起呼吸
            wobble = 0.55 + 0.45 * math.sin(self.clock * 2.1 + phase)
            wobble *= 0.72 + 0.28 * math.sin(self.clock * 3.6 + phase * 1.9)
            envelope = 0.55 + 0.45 * (1.0 - abs(index - (BARS - 1) / 2) / ((BARS - 1) / 2))
            amplitude = MIN_H + (height / 2.0 - MIN_H) * self.shown * wobble * envelope
            x = index * usable + (usable - BAR_W) / 2.0
            cr.rectangle(x, mid - amplitude, BAR_W, amplitude * 2)
        cr.fill()
        return False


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

        screen = self.get_screen()
        visual = screen.get_rgba_visual() if screen else None
        if visual is not None:
            self.set_visual(visual)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        outer = Gtk.Box(spacing=10)
        outer.get_style_context().add_class("pill")
        outer.set_margin_start(18)
        outer.set_margin_end(16)
        outer.set_margin_top(12)
        outer.set_margin_bottom(12)

        self.wave = Waveform()
        outer.pack_start(self.wave, True, True, 0)

        self.timer = Gtk.Label(label="")
        self.timer.get_style_context().add_class("timer")
        self.timer.set_width_chars(4)
        self.timer.set_xalign(0.5)
        outer.pack_end(self.timer, False, False, 0)

        frame = Gtk.EventBox()
        frame.set_visible_window(False)
        frame.add(outer)
        self.add(frame)

        self.state = "idle"
        self.level = 0.0
        self.started = 0.0

        self.connect("realize", self.on_realize)
        GLib.timeout_add(33, self.tick)

    # ---------- 外观 ----------
    def on_realize(self, *_args) -> None:
        gdk_window = self.get_window()
        if gdk_window is not None:
            gdk_window.input_shape_combine_region(cairo.Region(), 0, 0)
        self.place()

    def place(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        if monitor is None:
            return
        geo = monitor.get_geometry()
        width, height = self.get_size()
        self.move(geo.x + (geo.width - width) // 2, geo.y + geo.height - height)

    def tick(self) -> bool:
        self.wave.tick()
        if self.state == "listening":
            elapsed = int(time.monotonic() - self.started)
            self.timer.set_text(f"{elapsed // 60}:{elapsed % 60:02d}")
        return True

    # ---------- 状态 ----------
    def show_listening(self) -> None:
        if self.state != "listening":
            self.started = time.monotonic()
            self.timer.set_text("0:00")
        self.state = "listening"
        self.wave.active = True
        self.wave.level = 0.0
        self.show_all()
        self.place()

    def show_done(self) -> None:
        self.state = "done"
        self.wave.active = False
        self.timer.set_text("✓")
        self.show_all()
        GLib.timeout_add(1100, self.hide_soon)

    def show_error(self, message: str) -> None:
        self.state = "error"
        self.wave.active = False
        self.timer.set_text("!")
        self.show_all()
        GLib.timeout_add(2400, self.hide_soon)

    def hide_soon(self) -> bool:
        if self.state in ("done", "error"):
            self.state = "idle"
            self.hide()
        return False

    # ---------- 消息 ----------
    def on_line(self, line: str) -> None:
        if not line:
            return
        tag, _, body = line.partition(" ")
        if tag == "S":
            self.show_listening()
        elif tag == "L":
            try:
                self.level = float(body)
            except ValueError:
                pass
            self.wave.level = self.level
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
    """不连守护进程，自己演一遍，方便验证渲染。"""
    step = {"n": 0}

    def tick() -> bool:
        step["n"] += 1
        n = step["n"]
        if n == 1:
            indicator.on_line("S")
        elif n < 60:
            indicator.on_line(f"L {random.randint(5, 95)}")
        elif n == 60:
            indicator.on_line("F")
        return True

    GLib.timeout_add(100, tick)


def main() -> None:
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
