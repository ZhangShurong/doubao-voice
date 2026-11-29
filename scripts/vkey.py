#!/usr/bin/env python3
"""用 uinput 造一个虚拟键盘，模拟按键（无需 root，/dev/uinput 有 ACL）。

用法:
    python3 scripts/vkey.py hold 126 2.5     # 按住 KEY_RIGHTMETA 2.5 秒
    python3 scripts/vkey.py tap 125           # 点一下 LEFTSUPER
"""

import ctypes
import fcntl
import os
import struct
import sys
import time

EV_SYN = 0
EV_KEY = 1
SYN_REPORT = 0

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_DEV_SETUP = 0x405C5503
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

KEY_RIGHTMETA = 126
KEY_LEFTMETA = 125
KEY_SPACE = 57
KEY_ESC = 1


class InputId(ctypes.Structure):
    _fields_ = [
        ("bustype", ctypes.c_uint16),
        ("vendor", ctypes.c_uint16),
        ("product", ctypes.c_uint16),
        ("version", ctypes.c_uint16),
    ]


class UinputSetup(ctypes.Structure):
    _fields_ = [
        ("id", InputId),
        ("name", ctypes.c_char * 80),
        ("ff_effects_max", ctypes.c_uint32),
    ]


def emit(fd: int, etype: int, code: int, value: int) -> None:
    os.write(fd, struct.pack("llHHi", 0, 0, etype, code, value))


def main() -> None:
    action = sys.argv[1] if len(sys.argv) > 1 else "hold"
    code = int(sys.argv[2]) if len(sys.argv) > 2 else KEY_RIGHTMETA
    secs = float(sys.argv[3]) if len(sys.argv) > 3 else 2.0

    fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
    for key in (KEY_RIGHTMETA, KEY_LEFTMETA, KEY_SPACE, KEY_ESC):
        fcntl.ioctl(fd, UI_SET_KEYBIT, key)

    setup = UinputSetup()
    setup.id = InputId(0x03, 0x1234, 0x5678, 0x0001)
    setup.name = b"vox-test-keyboard"
    setup.ff_effects_max = 0
    fcntl.ioctl(fd, UI_DEV_SETUP, setup)
    fcntl.ioctl(fd, UI_DEV_CREATE)
    time.sleep(0.3)

    try:
        if action == "hold":
            emit(fd, EV_KEY, code, 1)
            emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(secs)
            emit(fd, EV_KEY, code, 0)
            emit(fd, EV_SYN, SYN_REPORT, 0)
        elif action == "chord":
            a, b = code, int(sys.argv[3])
            for k in (a, b):
                emit(fd, EV_KEY, k, 1); emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.05)
            for k in (b, a):
                emit(fd, EV_KEY, k, 0); emit(fd, EV_SYN, SYN_REPORT, 0)
        elif action == "tap":
            emit(fd, EV_KEY, code, 1)
            emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.05)
            emit(fd, EV_KEY, code, 0)
            emit(fd, EV_SYN, SYN_REPORT, 0)
        print(f"[vkey] {action} key={code} ok")
    finally:
        time.sleep(0.1)
        fcntl.ioctl(fd, UI_DEV_DESTROY)
        os.close(fd)


if __name__ == "__main__":
    main()
