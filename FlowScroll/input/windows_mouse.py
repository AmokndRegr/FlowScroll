"""Windows relative mouse motion, cursor confinement and tagged button replay."""

import ctypes
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication, QWindow

from FlowScroll.services.logging_service import logger

WM_INPUT = 0x00FF
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
RIDEV_REMOVE = 0x00000001
MOUSEEVENTF_HWHEEL = 0x1000


class RawInputDevice(ctypes.Structure):
    _fields_ = [
        ("usage_page", wintypes.USHORT),
        ("usage", wintypes.USHORT),
        ("flags", wintypes.DWORD),
        ("target", wintypes.HWND),
    ]


class RawInputHeader(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("size", wintypes.DWORD),
        ("device", wintypes.HANDLE),
        ("wparam", wintypes.WPARAM),
    ]


class RawMouse(ctypes.Structure):
    _fields_ = [
        ("flags", wintypes.USHORT),
        ("buttons", wintypes.ULONG),
        ("raw_buttons", wintypes.ULONG),
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("extra_info", wintypes.ULONG),
    ]


class RawMouseInput(ctypes.Structure):
    _fields_ = [("header", RawInputHeader), ("mouse", RawMouse)]


class MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouse_data", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra_info", wintypes.WPARAM),
    ]


class KeyInput(ctypes.Structure):
    _fields_ = [
        ("vk", wintypes.WORD),
        ("scan", wintypes.WORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra_info", wintypes.WPARAM),
    ]


class InputData(ctypes.Union):
    _fields_ = [("mouse", MouseInput), ("key", KeyInput)]


class Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("data", InputData)]


class RawMotionFilter(QAbstractNativeEventFilter):
    def __init__(self, user32, hwnd, on_motion):
        super().__init__()
        self.user32 = user32
        self.hwnd = hwnd
        self.on_motion = on_motion

    def nativeEventFilter(self, event_type, message):
        if event_type not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            return False, 0
        msg = wintypes.MSG.from_address(int(message))
        if msg.message == WM_INPUT and msg.hWnd == self.hwnd:
            packet = RawMouseInput()
            size = wintypes.UINT(ctypes.sizeof(packet))
            result = self.user32.GetRawInputData(
                msg.lParam, RID_INPUT, ctypes.byref(packet), ctypes.byref(size), ctypes.sizeof(RawInputHeader)
            )
            if result == ctypes.sizeof(packet) and packet.header.device and packet.header.type == 0:
                if not packet.mouse.flags & 1 and (packet.mouse.dx or packet.mouse.dy):
                    self.on_motion(packet.mouse.dx, packet.mouse.dy, msg.time)
        # Let Windows perform the normal WM_INPUT cleanup.
        return False, 0


class WindowsMouseInput(QObject):
    replay_requested = Signal(object, int, object)
    horizontal_wheel_requested = Signal(int, int)

    def __init__(self, on_motion, on_replay_failed):
        super().__init__()
        self.app = QGuiApplication.instance()
        if not isinstance(self.app, QGuiApplication):
            raise RuntimeError("A Qt GUI application is required for Windows raw mouse input")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.tick_count = ctypes.WinDLL("kernel32").GetTickCount
        self.tick_count.restype = wintypes.DWORD
        self.user32.GetRawInputData.argtypes = [
            wintypes.HANDLE,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.UINT),
            wintypes.UINT,
        ]
        self.user32.GetRawInputData.restype = wintypes.UINT
        self.user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RawInputDevice), wintypes.UINT, wintypes.UINT]
        self.user32.ClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
        self.user32.GetClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
        self.user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int]
        self.user32.SendInput.restype = wintypes.UINT
        self.on_replay_failed = on_replay_failed

        self.window = QWindow()
        self.window.create()
        hwnd = int(self.window.winId())
        self.filter = RawMotionFilter(self.user32, hwnd, on_motion)
        self._clip = None
        self._previous_clip = None
        if not self._register(RIDEV_INPUTSINK, hwnd):
            self.window.destroy()
            raise ctypes.WinError(ctypes.get_last_error())
        self.app.installNativeEventFilter(self.filter)
        self.replay_requested.connect(self._replay, Qt.ConnectionType.QueuedConnection)
        self.horizontal_wheel_requested.connect(self._send_horizontal_wheel, Qt.ConnectionType.QueuedConnection)

    def _register(self, flags, hwnd=None):
        device = RawInputDevice(1, 2, flags, hwnd)
        return self.user32.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device))

    def close(self):
        self.unlock_cursor()
        self.app.removeNativeEventFilter(self.filter)
        self._register(RIDEV_REMOVE)
        self.window.destroy()

    def lock_cursor(self, x, y):
        if self._clip is not None:
            return True
        previous_clip = wintypes.RECT()
        clip = wintypes.RECT(x, y, x + 1, y + 1)
        if not self.user32.GetClipCursor(ctypes.byref(previous_clip)):
            return False
        if not self.user32.ClipCursor(ctypes.byref(clip)):
            return False
        self._previous_clip = previous_clip
        self._clip = clip
        return True

    def unlock_cursor(self):
        if self._clip is None:
            return
        current = wintypes.RECT()
        if self.user32.GetClipCursor(ctypes.byref(current)) and bytes(current) == bytes(self._clip):
            if not self.user32.ClipCursor(ctypes.byref(self._previous_clip)):
                logger.warning("Failed to restore the Windows cursor bounds")
        self._clip = None
        self._previous_clip = None

    def replay(self, trigger, tag, *pressed):
        self.replay_requested.emit(trigger, tag, pressed)

    def send_horizontal_wheel(self, delta, tag):
        self.horizontal_wheel_requested.emit(delta, tag)

    def _send_horizontal_wheel(self, delta, tag):
        event = Input(0, InputData(mouse=MouseInput(0, 0, delta, MOUSEEVENTF_HWHEEL, 0, tag)))
        if self.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(Input)) != 1:
            logger.warning("Windows did not accept the remapped horizontal wheel event")

    def _replay(self, trigger, tag, pressed):
        if isinstance(trigger, int):
            down_flag = 0x0020 if trigger == 0 else 0x0080
            events = [
                Input(0, InputData(mouse=MouseInput(0, 0, trigger, down_flag if down else down_flag << 1, 0, tag)))
                for down in pressed
            ]
        else:
            vk, scan, extended = trigger
            flags = (0x0008 if scan else 0) | (0x0001 if extended else 0)
            events = [
                Input(1, InputData(key=KeyInput(0 if scan else vk, scan, flags | (0 if down else 0x0002), 0, tag)))
                for down in pressed
            ]
        inputs = (Input * len(events))(*events)
        sent = self.user32.SendInput(len(inputs), inputs, ctypes.sizeof(Input))
        if sent != len(inputs):
            if sent == 1 and len(inputs) == 2:
                sent += self.user32.SendInput(1, ctypes.byref(inputs[1]), ctypes.sizeof(Input))
            if sent != len(inputs):
                if not isinstance(trigger, int):
                    self.on_replay_failed(tag, len(inputs) - sent)
                logger.warning("Windows accepted %s of %s replayed input events", sent, len(inputs))
