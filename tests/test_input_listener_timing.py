import importlib
import sys
import types

import pytest


@pytest.mark.parametrize("side_names", [("x1", "x2"), ("button8", "button9"), ()])
def test_listener_initializes_with_platform_button_names(monkeypatch, side_names):
    listeners_module, _ = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import cfg

    buttons = types.SimpleNamespace(middle=object(), left=object(), right=object())
    for name in side_names:
        setattr(buttons, name, object())
    monkeypatch.setattr(listeners_module.mouse, "Button", buttons)
    listener = listeners_module.GlobalInputListener(_DummyBridge(), lambda: True)
    monkeypatch.setattr(cfg, "activation_mode", 0)
    monkeypatch.setattr(cfg, "activation_hotkey_click", "")
    assert listener._get_activation_mouse_button() is buttons.middle
    for index, hotkey in enumerate(("mouse_x1", "mouse_x2")):
        monkeypatch.setattr(cfg, "activation_hotkey_click", hotkey)
        expected = getattr(buttons, side_names[index]) if side_names else None
        assert listener._get_activation_mouse_button() is expected


def _import_listeners_with_fake_pynput(monkeypatch):
    fake_pynput = types.ModuleType("pynput")

    fake_keyboard = types.ModuleType("pynput.keyboard")

    class FakeKeyboardListener:
        def __init__(self, on_press=None, on_release=None):
            self.on_press = on_press
            self.on_release = on_release

        def start(self):
            return None

    class FakeKeyCode:
        def __init__(self, char=None, vk=None):
            self.char = char
            self.vk = vk

    class FakeKey:
        def __init__(self, name):
            self.name = name

    fake_keyboard.Listener = FakeKeyboardListener
    fake_keyboard.KeyCode = FakeKeyCode
    fake_keyboard.Key = FakeKey

    fake_mouse = types.ModuleType("pynput.mouse")

    class FakeButton:
        left = object()
        right = object()
        middle = object()
        x1 = object()
        x2 = object()

    class FakeController:
        position = (0, 0)

        def __init__(self):
            self.clicked = []

        def click(self, button):
            self.clicked.append(button)

    class FakeMouseListener:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            return None

    fake_mouse.Button = FakeButton
    fake_mouse.Controller = FakeController
    fake_mouse.Listener = FakeMouseListener

    fake_pynput.keyboard = fake_keyboard
    fake_pynput.mouse = fake_mouse

    fake_hotkeys = types.ModuleType("FlowScroll.core.hotkeys")

    def _normalize_hotkey_part(value):
        if not value:
            return ""
        return str(value).strip().lower()

    def _normalize_hotkey_string(value):
        if not value:
            return ""
        return "+".join(p for p in (_normalize_hotkey_part(x) for x in str(value).split("+")) if p)

    fake_hotkeys.normalize_hotkey_part = _normalize_hotkey_part
    fake_hotkeys.normalize_hotkey_string = _normalize_hotkey_string

    monkeypatch.setitem(sys.modules, "pynput", fake_pynput)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", fake_keyboard)
    monkeypatch.setitem(sys.modules, "pynput.mouse", fake_mouse)
    monkeypatch.setitem(sys.modules, "FlowScroll.core.hotkeys", fake_hotkeys)
    monkeypatch.delitem(sys.modules, "FlowScroll.input.listeners", raising=False)

    module = importlib.import_module("FlowScroll.input.listeners")
    monkeypatch.setitem(sys.modules, "FlowScroll.input.listeners", module)
    return module, FakeController


class _DummySignal:
    def __init__(self):
        self.count = 0

    def emit(self, *_args, **_kwargs):
        self.count += 1


class _DummyBridge:
    def __init__(self):
        self.show_overlay = _DummySignal()
        self.hide_overlay = _DummySignal()
        self.toggle_horizontal = _DummySignal()


class _SuppressingMouseListener:
    def __init__(self):
        self.suppressed = 0

    def suppress_event(self):
        self.suppressed += 1


@pytest.fixture
def windows_hold(monkeypatch):
    from unittest.mock import Mock

    from FlowScroll.core.config import cfg, runtime

    module, _ = _import_listeners_with_fake_pynput(monkeypatch)
    monkeypatch.setattr(module, "Timer", Mock())
    monkeypatch.setattr(module.time, "monotonic", Mock(return_value=10.0))
    monkeypatch.setattr(cfg, "activation_mode", 1)
    monkeypatch.setattr(cfg, "activation_hotkey_hold", "mouse_x1")
    monkeypatch.setattr(cfg, "suppress_hold_input", True)
    monkeypatch.setattr(cfg, "hold_input_timeout_ms", 200)
    monkeypatch.setattr(cfg, "activation_compat_mode", True)
    monkeypatch.setattr(cfg, "activation_delay_ms", 500)
    monkeypatch.setattr(cfg, "enable_horizontal", False)
    monkeypatch.setattr(cfg, "dead_zone", 10.0)
    monkeypatch.setattr(runtime, "active", False)
    monkeypatch.setattr(runtime, "virtual_mouse_offset", None)
    monkeypatch.setattr(runtime, "origin_pos", (0, 0))
    listener = module.GlobalInputListener(_DummyBridge(), lambda: True)
    listener.mouse_listener = _SuppressingMouseListener()
    listener._windows_mouse = Mock()
    event = types.SimpleNamespace(mouseData=1 << 16, time=100, flags=0)
    return module, listener, event


def test_suppressed_hold_crosses_dead_zone_and_releases_cursor(windows_hold):
    from FlowScroll.core.config import runtime

    _, listener, event = windows_hold
    assert listener.win32_event_filter(0x020B, event) is False
    listener._on_raw_mouse_motion(0, 10, 101)
    assert not runtime.active
    listener._on_raw_mouse_motion(0, 1, 102)
    assert runtime.active
    assert runtime.virtual_mouse_offset == (0, 11)
    listener._windows_mouse.lock_cursor.assert_called_once()
    listener._on_raw_mouse_motion(0, -11, 103)
    assert runtime.virtual_mouse_offset == (0, 0)

    assert listener.win32_event_filter(0x020C, event) is False
    assert listener.mouse_listener.suppressed == 2
    assert not runtime.active
    assert runtime.virtual_mouse_offset is None
    listener._windows_mouse.unlock_cursor.assert_called_once()
    listener._windows_mouse.replay.assert_not_called()


def _wheel_event(delta, *, tick=101, flags=0):
    return types.SimpleNamespace(mouseData=(delta & 0xFFFF) << 16, time=tick, flags=flags)


def test_wheel_takeover_starts_with_first_delta_and_lasts_until_release(windows_hold, monkeypatch):
    from unittest.mock import call

    from FlowScroll.core.config import cfg, runtime

    module, listener, button = windows_hold
    monkeypatch.setattr(cfg, "hold_wheel_takeover", True)
    monkeypatch.setattr(cfg, "reverse_x", True)
    listener.win32_event_filter(0x020B, button)
    hold = listener._suppressed_hold

    assert listener.win32_event_filter(0x020A, _wheel_event(30)) is False
    hold.timer.cancel.assert_called_once()
    module.time.monotonic.return_value = 11.0
    listener._timeout_hold(hold)
    listener._on_raw_mouse_motion(0, 80, 1100)
    assert listener.win32_event_filter(0x020A, _wheel_event(-120, tick=1101)) is False
    assert listener.win32_event_filter(0x020E, _wheel_event(120)) is True
    assert listener.win32_event_filter(0x020A, _wheel_event(120, flags=1)) is True
    assert listener.win32_event_filter(0x020C, button) is False
    assert listener.win32_event_filter(0x020A, _wheel_event(120)) is True

    assert listener.mouse_listener.suppressed == 4
    assert listener._windows_mouse.send_horizontal_wheel.call_args_list == [
        call(-30, hold.replay_tag),
        call(120, hold.replay_tag),
    ]
    assert not runtime.active
    listener._windows_mouse.lock_cursor.assert_not_called()
    listener._windows_mouse.replay.assert_not_called()


@pytest.mark.parametrize("first", ["motion", "timeout", "release", "disabled", "stale"])
def test_wheel_passes_through_without_claiming_the_hold(windows_hold, monkeypatch, first):
    from FlowScroll.core.config import cfg, runtime

    module, listener, button = windows_hold
    monkeypatch.setattr(cfg, "hold_wheel_takeover", first != "disabled")
    listener.win32_event_filter(0x020B, button)
    hold = listener._suppressed_hold
    if first == "motion":
        listener._on_raw_mouse_motion(0, 11, 101)
        assert runtime.active
    elif first == "timeout":
        module.time.monotonic.return_value = hold.deadline
    elif first == "release":
        listener.win32_event_filter(0x020C, button)

    wheel = _wheel_event(120, tick=99 if first == "stale" else 102)
    assert listener.win32_event_filter(0x020A, wheel) is True
    listener._windows_mouse.send_horizontal_wheel.assert_not_called()
    if first == "timeout":
        listener._windows_mouse.replay.assert_called_once_with(1, hold.replay_tag, True)
    elif first == "release":
        listener._windows_mouse.replay.assert_called_once_with(1, hold.replay_tag, True, False)


def test_suppressed_hold_short_tap_replays_complete_click(windows_hold):
    from FlowScroll.core.config import runtime

    _, listener, event = windows_hold
    listener.win32_event_filter(0x020B, event)
    hold = listener._suppressed_hold
    listener.win32_event_filter(0x020C, event)
    listener._timeout_hold(hold)

    assert not runtime.active
    listener._windows_mouse.replay.assert_called_once_with(1, hold.replay_tag, True, False)


@pytest.mark.parametrize("mode, suppress", [(0, True), (1, False)])
def test_mouse_suppression_only_applies_when_enabled_in_hold_mode(windows_hold, monkeypatch, mode, suppress):
    from FlowScroll.core.config import cfg

    _, listener, event = windows_hold
    monkeypatch.setattr(cfg, "activation_mode", mode)
    monkeypatch.setattr(cfg, "activation_hotkey_click", "mouse_x1")
    monkeypatch.setattr(cfg, "suppress_hold_input", suppress)

    assert listener.win32_event_filter(0x020B, event) is True
    assert listener.win32_event_filter(0x020C, event) is True
    assert listener.mouse_listener.suppressed == 0
    listener._windows_mouse.replay.assert_not_called()


@pytest.mark.parametrize("down_already_delivered", [False, True])
def test_suppressed_hold_timeout_preserves_button_order(windows_hold, down_already_delivered):
    from unittest.mock import call

    from FlowScroll.core.config import runtime

    module, listener, event = windows_hold
    listener.win32_event_filter(0x020B, event)
    hold = listener._suppressed_hold
    module.time.monotonic.return_value = 10.3
    listener._on_raw_mouse_motion(0, 50, 400)
    listener._timeout_hold(hold)
    listener._on_raw_mouse_motion(0, 50, 401)
    if down_already_delivered:
        injected = types.SimpleNamespace(mouseData=1 << 16, dwExtraInfo=hold.replay_tag)
        assert listener.win32_event_filter(0x020B, injected) is False

    assert listener.win32_event_filter(0x020C, event) is False

    assert not runtime.active
    if down_already_delivered:
        assert listener.mouse_listener.suppressed == 1
        listener._windows_mouse.replay.assert_called_once_with(1, hold.replay_tag, True)
    else:
        assert listener.mouse_listener.suppressed == 2
        assert listener._windows_mouse.replay.call_args_list == [
            call(1, hold.replay_tag, True),
            call(1, hold.replay_tag, False),
        ]


@pytest.fixture
def windows_keyboard_hold(windows_hold, monkeypatch):
    from unittest.mock import Mock

    from FlowScroll.core.config import cfg

    module, listener, _ = windows_hold
    monkeypatch.setattr(cfg, "activation_hotkey_hold", "ctrl")
    listener.key_manager = types.SimpleNamespace(
        listener=Mock(),
        win32_key_name=lambda _message, vk: {0xA2: "ctrl", 0x41: "a"}.get(vk),
    )
    ctrl = types.SimpleNamespace(vkCode=0xA2, scanCode=0x1D, flags=0, dwExtraInfo=0, time=100)
    return module, listener, ctrl


def test_suppressed_ctrl_uses_dead_zone_and_swallows_both_edges(windows_keyboard_hold):
    from FlowScroll.core.config import runtime

    _, listener, ctrl = windows_keyboard_hold
    assert listener.win32_keyboard_event_filter(0x0100, ctrl) is False
    listener._on_raw_mouse_motion(0, 10, 101)
    assert not runtime.active
    listener._on_raw_mouse_motion(0, 1, 102)
    assert runtime.active
    assert listener.activation_input_source == "keyboard"
    assert runtime.virtual_mouse_offset == (0, 11)

    assert listener.win32_keyboard_event_filter(0x0101, ctrl) is False
    assert not runtime.active
    assert listener.key_manager.listener.suppress_event.call_count == 2
    listener._windows_mouse.unlock_cursor.assert_called_once()
    listener._windows_mouse.replay.assert_not_called()


@pytest.mark.parametrize("timed_out", [False, True])
def test_unconsumed_ctrl_replays_and_never_activates(windows_keyboard_hold, timed_out):
    from unittest.mock import call

    from FlowScroll.core.config import runtime

    module, listener, ctrl = windows_keyboard_hold
    listener.win32_keyboard_event_filter(0x0100, ctrl)
    hold = listener._suppressed_hold
    if timed_out:
        module.time.monotonic.return_value = 11.1
        listener._timeout_hold(hold)
        listener._on_raw_mouse_motion(0, 80, 1101)
    assert listener.win32_keyboard_event_filter(0x0101, ctrl) is False
    assert not runtime.active
    if timed_out:
        assert listener._windows_mouse.replay.call_args_list == [
            call(hold.trigger, hold.replay_tag, True),
            call(hold.trigger, hold.replay_tag, False),
        ]
    else:
        listener._windows_mouse.replay.assert_called_once_with(hold.trigger, hold.replay_tag, True, False)


def test_waiting_ctrl_passes_other_shortcuts_in_native_order(windows_keyboard_hold):
    from unittest.mock import call

    from FlowScroll.core.config import runtime

    _, listener, ctrl = windows_keyboard_hold
    letter = types.SimpleNamespace(vkCode=0x41, scanCode=0x1E, flags=0, dwExtraInfo=0, time=101)
    listener.win32_keyboard_event_filter(0x0100, ctrl)
    hold = listener._suppressed_hold
    assert listener.win32_keyboard_event_filter(0x0100, letter) is False
    assert hold.timed_out
    ctrl_replay = types.SimpleNamespace(**vars(ctrl))
    ctrl_replay.dwExtraInfo = hold.replay_tag
    assert listener.win32_keyboard_event_filter(0x0100, ctrl_replay) is False
    assert listener.win32_keyboard_event_filter(0x0101, ctrl) is False
    auxiliary_tag = listener._windows_mouse.replay.call_args_list[1].args[1]
    assert listener._windows_mouse.replay.call_args_list == [
        call(hold.trigger, hold.replay_tag, True),
        call((0x41, 0x1E, False), auxiliary_tag, True),
        call(hold.trigger, hold.replay_tag, False),
    ]
    listener._on_raw_mouse_motion(0, 80, 103)
    assert not runtime.active


def test_keyboard_chord_only_consumes_its_trigger_key(windows_keyboard_hold, monkeypatch):
    from FlowScroll.core.config import cfg, runtime

    _, listener, ctrl = windows_keyboard_hold
    monkeypatch.setattr(cfg, "activation_hotkey_hold", "ctrl+a")
    letter = types.SimpleNamespace(vkCode=0x41, scanCode=0x1E, flags=0, dwExtraInfo=0, time=101)
    assert listener.win32_keyboard_event_filter(0x0100, ctrl) is True
    assert listener.win32_keyboard_event_filter(0x0100, letter) is False
    listener._on_raw_mouse_motion(0, 11, 102)
    assert runtime.active
    assert listener.win32_keyboard_event_filter(0x0101, ctrl) is True
    assert not runtime.active
    assert listener.win32_keyboard_event_filter(0x0101, letter) is False
    listener._windows_mouse.replay.assert_not_called()


def test_wheel_takeover_ends_when_any_chord_key_is_released(windows_keyboard_hold, monkeypatch):
    from FlowScroll.core.config import cfg

    _, listener, ctrl = windows_keyboard_hold
    monkeypatch.setattr(cfg, "activation_hotkey_hold", "ctrl+a")
    monkeypatch.setattr(cfg, "hold_wheel_takeover", True)
    letter = types.SimpleNamespace(vkCode=0x41, scanCode=0x1E, flags=0, dwExtraInfo=0, time=101)

    assert listener.win32_keyboard_event_filter(0x0100, ctrl) is True
    assert listener.win32_keyboard_event_filter(0x0100, letter) is False
    hold = listener._suppressed_hold
    assert listener.win32_event_filter(0x020A, _wheel_event(120, tick=102)) is False
    assert listener.win32_keyboard_event_filter(0x0101, ctrl) is True
    assert listener.win32_event_filter(0x020A, _wheel_event(120, tick=103)) is True
    assert listener.win32_keyboard_event_filter(0x0100, ctrl) is True
    assert listener.win32_event_filter(0x020A, _wheel_event(-120, tick=104)) is True
    assert listener.win32_keyboard_event_filter(0x0101, letter) is False
    listener._windows_mouse.send_horizontal_wheel.assert_called_once_with(-120, hold.replay_tag)
    listener._windows_mouse.replay.assert_not_called()


def test_delayed_activation_uses_realtime_mouse_position(monkeypatch):
    listeners_module, FakeController = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    class FakeTimer:
        last_instance = None

        def __init__(self, _delay, callback):
            self.callback = callback
            self.daemon = False
            self.started = False
            FakeTimer.last_instance = self

        def start(self):
            self.started = True

        def cancel(self):
            return None

    monkeypatch.setattr(listeners_module, "Timer", FakeTimer)

    with STATE_LOCK:
        cfg.activation_mode = 0
        cfg.activation_compat_mode = True
        cfg.activation_delay_ms = 120
        runtime.active = False
        runtime.origin_pos = (0, 0)

    listener = listeners_module.GlobalInputListener(_DummyBridge(), lambda: True, None)

    FakeController.position = (10, 20)
    listener._handle_activation_press(10, 20, "mouse")
    assert FakeTimer.last_instance is not None
    assert FakeTimer.last_instance.started is True

    # 在定时器触发前移动鼠标，起点应使用最新位置。
    FakeController.position = (200, 300)
    FakeTimer.last_instance.callback()

    with STATE_LOCK:
        assert runtime.active is True
        assert runtime.origin_pos == (200, 300)


def test_click_mode_debounce_uses_monotonic(monkeypatch):
    listeners_module, _ = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    bridge = _DummyBridge()
    listener = listeners_module.GlobalInputListener(bridge, lambda: True, None)

    class _FakeTime:
        def __init__(self):
            self.values = [100.0, 100.05]

        def monotonic(self):
            return self.values.pop(0)

        def time(self):
            raise AssertionError("time.time should not be used for debounce")

    fake_time = _FakeTime()
    monkeypatch.setattr(listeners_module.time, "monotonic", fake_time.monotonic)
    monkeypatch.setattr(listeners_module.time, "time", fake_time.time)

    with STATE_LOCK:
        cfg.activation_mode = 0
        runtime.active = False
        runtime.origin_pos = (0, 0)

    listener._activate_now(1, 1, "mouse")
    with STATE_LOCK:
        assert runtime.active is True
        assert runtime.origin_pos == (1, 1)
    assert bridge.show_overlay.count == 1

    listener._activate_now(2, 2, "mouse")
    with STATE_LOCK:
        assert runtime.active is True
        assert runtime.origin_pos == (1, 1)
    assert bridge.show_overlay.count == 1


def test_delayed_activation_cancelled_before_timer_fire_does_not_activate(monkeypatch):
    listeners_module, FakeController = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    class FakeTimer:
        last_instance = None

        def __init__(self, _delay, callback):
            self.callback = callback
            self.daemon = False
            self.started = False
            self.cancelled = False
            FakeTimer.last_instance = self

        def start(self):
            self.started = True

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(listeners_module, "Timer", FakeTimer)

    with STATE_LOCK:
        cfg.activation_mode = 1
        cfg.activation_compat_mode = True
        cfg.activation_delay_ms = 120
        runtime.active = False
        runtime.origin_pos = (0, 0)

    bridge = _DummyBridge()
    listener = listeners_module.GlobalInputListener(bridge, lambda: True, None)

    FakeController.position = (10, 20)
    listener._handle_activation_press(10, 20, "mouse")
    listener._handle_activation_release("mouse")

    assert FakeTimer.last_instance is not None
    assert FakeTimer.last_instance.cancelled is True

    FakeController.position = (200, 300)
    FakeTimer.last_instance.callback()

    with STATE_LOCK:
        assert runtime.active is False
        assert runtime.origin_pos == (0, 0)
    assert bridge.show_overlay.count == 0


def test_left_or_right_click_cancels_active_scroll_without_suppressing(monkeypatch):
    listeners_module, _ = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    bridge = _DummyBridge()
    listener = listeners_module.GlobalInputListener(bridge, lambda: True, None)

    with STATE_LOCK:
        cfg.activation_mode = 0
        runtime.active = True
        runtime.origin_pos = (100, 100)

    listener.on_click(120, 130, listeners_module.mouse.Button.left, True)

    with STATE_LOCK:
        assert runtime.active is False
    assert bridge.hide_overlay.count == 1

    with STATE_LOCK:
        runtime.active = True

    listener.on_click(120, 130, listeners_module.mouse.Button.right, True)

    with STATE_LOCK:
        assert runtime.active is False
    assert bridge.hide_overlay.count == 2


def test_win32_delayed_middle_short_click_is_suppressed_then_replayed(monkeypatch):
    listeners_module, _ = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    class FakeTimer:
        def __init__(self, _delay, _callback):
            self.daemon = False

        def start(self):
            return None

        def cancel(self):
            return None

    monkeypatch.setattr(listeners_module, "Timer", FakeTimer)

    bridge = _DummyBridge()
    listener = listeners_module.GlobalInputListener(bridge, lambda: True, None)
    listener.mouse_listener = _SuppressingMouseListener()

    with STATE_LOCK:
        cfg.activation_mode = 0
        cfg.activation_compat_mode = True
        cfg.activation_delay_ms = 120
        cfg.activation_hotkey_click = ""
        runtime.active = False
        runtime.origin_pos = (0, 0)

    assert listener.win32_event_filter(0x0207, None) is None
    assert listener.win32_event_filter(0x0208, None) is None

    assert listener.mouse_listener.suppressed == 2
    assert listener._mouse_controller.clicked == [listeners_module.mouse.Button.middle]
    assert bridge.show_overlay.count == 0
    assert bridge.hide_overlay.count == 0
    with STATE_LOCK:
        assert runtime.active is False
        assert runtime.origin_pos == (0, 0)


def test_win32_delayed_middle_hold_does_not_replay_after_activation(monkeypatch):
    listeners_module, FakeController = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    class FakeTimer:
        last_instance = None

        def __init__(self, _delay, callback):
            self.callback = callback
            self.daemon = False
            FakeTimer.last_instance = self

        def start(self):
            return None

        def cancel(self):
            return None

    monkeypatch.setattr(listeners_module, "Timer", FakeTimer)

    bridge = _DummyBridge()
    listener = listeners_module.GlobalInputListener(bridge, lambda: True, None)
    listener.mouse_listener = _SuppressingMouseListener()

    with STATE_LOCK:
        cfg.activation_mode = 0
        cfg.activation_compat_mode = True
        cfg.activation_delay_ms = 120
        cfg.activation_hotkey_click = ""
        runtime.active = False

    FakeController.position = (30, 40)
    assert listener.win32_event_filter(0x0207, None) is None
    FakeTimer.last_instance.callback()
    assert listener.win32_event_filter(0x0208, None) is None

    assert listener.mouse_listener.suppressed == 2
    assert listener._mouse_controller.clicked == []
    with STATE_LOCK:
        assert runtime.active is True
        assert runtime.origin_pos == (30, 40)


def test_win32_replayed_middle_callbacks_do_not_reactivate(monkeypatch):
    listeners_module, _ = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    bridge = _DummyBridge()
    listener = listeners_module.GlobalInputListener(bridge, lambda: True, None)

    with STATE_LOCK:
        cfg.activation_mode = 0
        runtime.active = False

    with listener._activation_state_lock:
        listener._middle_replay_active = True
    assert listener.win32_event_filter(0x0207, None) is True
    with listener._activation_state_lock:
        listener._middle_replay_active = False

    listener.on_click(0, 0, listeners_module.mouse.Button.middle, True)

    with STATE_LOCK:
        assert runtime.active is False
    assert bridge.show_overlay.count == 0


def test_win32_active_delayed_middle_click_is_suppressed_to_close(monkeypatch):
    listeners_module, FakeController = _import_listeners_with_fake_pynput(monkeypatch)
    from FlowScroll.core.config import STATE_LOCK, cfg, runtime

    bridge = _DummyBridge()
    listener = listeners_module.GlobalInputListener(bridge, lambda: True, None)
    listener.mouse_listener = _SuppressingMouseListener()

    with STATE_LOCK:
        cfg.activation_mode = 0
        cfg.activation_compat_mode = True
        cfg.activation_delay_ms = 120
        cfg.activation_hotkey_click = ""
        runtime.active = True
        runtime.origin_pos = (10, 20)

    FakeController.position = (200, 300)

    assert listener.win32_event_filter(0x0207, None) is None

    assert listener.mouse_listener.suppressed == 1
    assert bridge.hide_overlay.count == 1
    with STATE_LOCK:
        assert runtime.active is False
