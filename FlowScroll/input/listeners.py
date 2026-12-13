import math
import platform
import threading
import time
from ctypes import c_short
from dataclasses import dataclass
from importlib import import_module
from threading import Timer

try:
    keyboard = import_module("pynput.keyboard")
except ImportError:
    keyboard = None

try:
    mouse = import_module("pynput.mouse")
except ImportError:
    mouse = None

from FlowScroll.core.config import STATE_LOCK, cfg, runtime
from FlowScroll.core.hotkeys import normalize_hotkey_part, normalize_hotkey_string
from FlowScroll.services.logging_service import logger
from FlowScroll.constants import DOUBLE_CLICK_THRESHOLD, WINDOWS_INPUT_REPLAY_PREFIX


WM_MOUSEWHEEL = 0x020A
LLMHF_INJECTED = 0x01


@dataclass
class SuppressedHold:
    trigger: int | tuple[int, int, bool]
    deadline: float
    start_tick: int
    replay_tag: int
    keys: frozenset[str] = frozenset()
    offset: tuple[int, int] = (0, 0)
    consumed: bool = False
    wheel_active: bool = False
    timed_out: bool = False
    replayed_down: bool = False
    timer: Timer | None = None

    @property
    def source(self) -> str:
        return "keyboard" if self.keys else "mouse"


class KeyboardManager:
    """键盘监听管理器：捕获按键按下/释放事件并分发回调。"""

    def __init__(self, on_press_callback, on_release_callback, event_filter=None):
        """初始化键盘管理器，绑定按下和释放回调。"""
        if keyboard is None:
            raise ImportError("pynput.keyboard is unavailable")
        options = {"win32_event_filter": event_filter} if event_filter is not None else {}
        self.listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release, **options)
        self.current_keys = set()
        self._keys_lock = threading.Lock()
        self.on_press_callback = on_press_callback
        self.on_release_callback = on_release_callback

    def start(self):
        """启动键盘监听线程。"""
        self.listener.start()

    def _get_key_name(self, key):
        """将 pynput 的 KeyCode / Key 转换为标准化的键名字符串。"""
        if isinstance(key, keyboard.KeyCode):
            if key.char:
                # 某些平台上，Ctrl+字母可能会产生控制字符，
                # 例如 Ctrl+K -> '\x0b'，这里将其还原为字母。
                if len(key.char) == 1 and 1 <= ord(key.char) <= 26:
                    return chr(ord(key.char) + 96)
                return key.char.lower()
            vk = getattr(key, "vk", None)
            if isinstance(vk, int):
                # 大写字母 A-Z。
                if 65 <= vk <= 90:
                    return chr(vk + 32)
                # 数字 0-9。
                if 48 <= vk <= 57:
                    return chr(vk)
            return None
        if isinstance(key, keyboard.Key):
            return key.name
        return None

    def _normalize_key_name(self, key_name):
        """将修饰键别名统一为 ctrl/alt/shift/meta，再通过 hotkey 模块归一化。"""
        if "ctrl" in key_name:
            key_name = "ctrl"
        elif "alt" in key_name:
            key_name = "alt"
        elif "shift" in key_name:
            key_name = "shift"
        elif "cmd" in key_name:
            key_name = "meta"
        return normalize_hotkey_part(key_name)

    def win32_key_name(self, message, vk):
        # Match the same layout-aware key names as the regular pynput callback.
        try:
            key = self.listener._event_to_key(message, vk)
        except OSError:
            return None
        name = self._get_key_name(key)
        return self._normalize_key_name(name) if name else None

    def on_press(self, key):
        """按键按下回调：归一化键名后添加到当前按键集合并分发。"""
        key_name = self._get_key_name(key)
        if not key_name:
            return

        normalized = self._normalize_key_name(key_name)
        with self._keys_lock:
            self.current_keys.add(normalized)
            snapshot = set(self.current_keys)
        self.on_press_callback(normalized, snapshot)

    def on_release(self, key):
        """按键释放回调：归一化键名后从当前按键集合移除并分发。"""
        key_name = self._get_key_name(key)
        if not key_name:
            return

        normalized = self._normalize_key_name(key_name)
        with self._keys_lock:
            self.current_keys.discard(normalized)
            snapshot = set(self.current_keys)
        self.on_release_callback(normalized, snapshot)


class GlobalInputListener:
    """统一管理鼠标和键盘的输入拦截与分发。"""

    def __init__(self, bridge, is_app_allowed_callback, scroll_engine=None):
        """初始化全局输入监听器，配置热键映射和延迟启动参数。"""
        if mouse is None:
            raise ImportError("pynput.mouse is unavailable")
        self.bridge = bridge
        self.is_app_allowed_callback = is_app_allowed_callback
        self.scroll_engine = scroll_engine
        self.mouse_listener = None
        self.key_manager = None
        self.keyboard_hook_available = True
        self.mouse_hook_available = True
        self.last_activation_press_time = 0.0
        self.mouse_hotkey_map = {
            "mouse_middle": mouse.Button.middle,
        }
        # Xorg uses button8/button9; some backends expose no side buttons at all.
        for hotkey, native_name, xorg_name in (
            ("mouse_x1", "x1", "button8"),
            ("mouse_x2", "x2", "button9"),
        ):
            button = getattr(mouse.Button, native_name, None)
            if button is None:
                button = getattr(mouse.Button, xorg_name, None)
            if button is not None:
                self.mouse_hotkey_map[hotkey] = button
        self.horizontal_hotkey_active = False
        self.activation_hotkey_active = False
        self.activation_input_source = None

        # 延迟启动模式：按键或鼠标按住达到阈值后才真正启用。
        self._pending_activation_timer = None
        self._pending_activation_source = None
        self._pressed_activation_sources = {"mouse": False, "keyboard": False}
        # Windows 延迟激活会先拦截中键按下/松开；若最终判定为短按，
        # 再重放一组完整点击，避免目标应用只收到 MButtonDown。
        self._delayed_middle_press_can_replay = False
        self._delayed_middle_press_activated = False
        self._middle_replay_active = False
        self._replayed_middle_callbacks_pending = 0
        # 复用单个鼠标控制器实例，避免每次读取位置时重新创建。
        self._activation_state_lock = threading.RLock()
        self._mouse_controller = mouse.Controller()
        self._windows_mouse = None
        self._suppressed_hold: SuppressedHold | None = None
        self._hold_sequence = 0
        self._windows_pressed_keys: dict[int, str] = {}
        self._keyboard_replays: dict[int, int] = {}
        self._motion_start_tick = 0
        self._stopping = False

    def _get_keyboard_hotkey_parts(self, hotkey):
        """解析键盘快捷键字符串为标准化按键集合，鼠标热键返回空集。"""
        hotkey = normalize_hotkey_string(hotkey)
        if not hotkey or hotkey.startswith("mouse_"):
            return set()
        alias_fallback = {
            "capslock": "caps_lock",
            "numlock": "num_lock",
            "scrolllock": "scroll_lock",
        }
        normalized_parts = []
        for raw_part in hotkey.split("+"):
            part = normalize_hotkey_part(raw_part)
            part = alias_fallback.get(part, part)
            if part:
                normalized_parts.append(part)
        return set(normalized_parts)

    def _is_keyboard_hotkey_active(self, hotkey, current_keys):
        """判断指定键盘快捷键组合是否全部处于按下状态。"""
        target_keys = self._get_keyboard_hotkey_parts(hotkey)
        return bool(target_keys) and target_keys.issubset(current_keys)

    def _get_horizontal_mouse_button(self):
        """获取横向滚动热键对应的鼠标按钮，非鼠标热键时返回 None。"""
        with STATE_LOCK:
            hotkey = normalize_hotkey_string(cfg.horizontal_hotkey)
        return self.mouse_hotkey_map.get(hotkey)

    def _get_activation_hotkey(self):
        """根据激活模式（点击/长按）返回当前启用的快捷键字符串。"""
        with STATE_LOCK:
            if cfg.activation_mode == 1:
                return normalize_hotkey_string(cfg.activation_hotkey_hold)
            return normalize_hotkey_string(cfg.activation_hotkey_click)

    def _get_activation_mouse_button(self):
        """获取激活热键对应的鼠标按钮，默认为中键。"""
        hotkey = self._get_activation_hotkey()
        if not hotkey:
            return mouse.Button.middle
        return self.mouse_hotkey_map.get(hotkey)

    def _uses_default_middle_activation(self):
        """判断是否使用默认的中键激活（即未自定义激活快捷键）。"""
        return not self._get_activation_hotkey()

    def _set_active(self, active, x=None, y=None, source=None, *, offset=(0, 0), motion_tick=None):
        """设置滚动激活/关闭状态，更新 origin_pos 并触发 overlay 显示/隐藏。"""
        with self._activation_state_lock:
            if active and self._stopping:
                return
            if active:
                virtual_offset = None
                if self._windows_mouse is not None and x is not None and y is not None:
                    if self._windows_mouse.lock_cursor(x, y):
                        virtual_offset = offset
                        self._motion_start_tick = (
                            self._windows_mouse.tick_count() if motion_tick is None else motion_tick
                        )
                    else:
                        logger.warning("Failed to confine the Windows cursor")
                with STATE_LOCK:
                    if x is not None and y is not None:
                        runtime.origin_pos = (x, y)
                    runtime.virtual_mouse_offset = virtual_offset
                    runtime.active = True
                if source == "mouse" and self._delayed_middle_press_can_replay:
                    self._delayed_middle_press_activated = True
                self.activation_input_source = source
                self.bridge.show_overlay.emit()
                if self.scroll_engine is not None:
                    self.scroll_engine.wake()
                return

            with STATE_LOCK:
                currently_active = runtime.active
                runtime.active = False
                runtime.virtual_mouse_offset = None
            if self._windows_mouse is not None:
                self._windows_mouse.unlock_cursor()
            if currently_active:
                self.activation_input_source = None
                self.bridge.hide_overlay.emit()

    def _toggle_active(self, x, y, source):
        """切换滚动激活状态：当前激活则关闭，否则激活。"""
        with STATE_LOCK:
            currently_active = runtime.active
        if currently_active:
            self._set_active(False)
        else:
            self._set_active(True, x, y, source)

    def _should_delay_activation(self):
        """判断是否应使用延迟启动模式（compat_mode 且 delay_ms > 0）。"""
        with STATE_LOCK:
            return bool(cfg.activation_compat_mode) and int(cfg.activation_delay_ms) > 0

    def _cancel_pending_activation(self, source=None):
        """取消待执行的延迟激活定时器，可限定仅取消特定来源。"""
        with self._activation_state_lock:
            if source is not None and self._pending_activation_source != source:
                return
            timer = self._pending_activation_timer
            self._pending_activation_timer = None
            self._pending_activation_source = None
        if timer:
            timer.cancel()

    def _activate_now(self, x, y, source):
        """立即执行激活逻辑：长按模式直接激活，点击模式还需防止双击误触。"""
        if not self.is_app_allowed_callback():
            return

        with STATE_LOCK:
            activation_mode = cfg.activation_mode

        if activation_mode == 1:
            self._set_active(True, x, y, source)
            return

        current_time = time.monotonic()
        if current_time - self.last_activation_press_time < DOUBLE_CLICK_THRESHOLD:
            return
        self.last_activation_press_time = current_time
        self._toggle_active(x, y, source)

    def _schedule_activation(self, x, y, source):
        """安排延迟激活：在指定延迟后检查按键仍按住才真正激活。"""
        self._cancel_pending_activation()
        with STATE_LOCK:
            delay_s = max(0, int(cfg.activation_delay_ms)) / 1000.0

        def _fire():
            with self._activation_state_lock:
                if self._pending_activation_timer is not timer:
                    return
                self._pending_activation_timer = None
                self._pending_activation_source = None
                if self._pressed_activation_sources.get(source, False):
                    current_x, current_y = self._mouse_controller.position
                    self._activate_now(current_x, current_y, source)

        timer = Timer(delay_s, _fire)
        timer.daemon = True
        with self._activation_state_lock:
            self._pending_activation_source = source
            self._pending_activation_timer = timer
        timer.start()

    def _handle_activation_press(self, x, y, source):
        """处理激活键按下事件：惯性中先打断再激活；点击模式下再次按下则关闭；支持延迟启动。"""
        if self.scroll_engine and self.scroll_engine._is_inertia_active():
            self.scroll_engine.interrupt_inertia()

        # 单击启用模式下，如果当前已经处于激活状态，
        # 再次按下触发键应立即关闭，不受延迟启动影响。
        with STATE_LOCK:
            click_mode_and_active = cfg.activation_mode == 0 and runtime.active
        if click_mode_and_active:
            self._cancel_pending_activation()
            self._set_active(False)
            return

        with self._activation_state_lock:
            self._pressed_activation_sources[source] = True
        if self._should_delay_activation():
            self._schedule_activation(x, y, source)
            return

        self._activate_now(x, y, source)

    def _handle_activation_release(self, source):
        """处理激活键释放事件：长按模式下松开即关闭滚动；取消待执行的延迟激活。"""
        with self._activation_state_lock:
            self._pressed_activation_sources[source] = False
        self._cancel_pending_activation(source)

        with STATE_LOCK:
            activation_mode = cfg.activation_mode
        if activation_mode == 1 and self.activation_input_source == source:
            self._set_active(False)

    def _on_key_press(self, key_name, current_keys):
        """键盘按下事件：检查横向热键和激活热键状态，打断惯性。"""
        # 惯性运行中，按下非修饰键时直接打断惯性。
        if self.scroll_engine and self.scroll_engine._is_inertia_active():
            modifier_only = {"ctrl", "alt", "shift", "meta"}
            if key_name not in modifier_only:
                self.scroll_engine.interrupt_inertia()

        with STATE_LOCK:
            horizontal_hotkey = cfg.horizontal_hotkey
        if self._is_keyboard_hotkey_active(horizontal_hotkey, current_keys):
            if not self.horizontal_hotkey_active:
                self.horizontal_hotkey_active = True
                self.bridge.toggle_horizontal.emit()
        else:
            self.horizontal_hotkey_active = False

        activation_hotkey = self._get_activation_hotkey()
        if self._windows_mouse is not None:
            with STATE_LOCK:
                if cfg.activation_mode == 1 and cfg.suppress_hold_input:
                    return
        if self._is_keyboard_hotkey_active(activation_hotkey, current_keys):
            if self.activation_hotkey_active:
                return
            self.activation_hotkey_active = True
            x, y = self._mouse_controller.position
            self._handle_activation_press(x, y, "keyboard")
        else:
            with self._activation_state_lock:
                self._pressed_activation_sources["keyboard"] = False
            self._cancel_pending_activation("keyboard")
            self.activation_hotkey_active = False

    def _on_key_release(self, _key_name, current_keys):
        """键盘释放事件：更新热键激活状态，处理激活键释放。"""
        with STATE_LOCK:
            horizontal_hotkey = cfg.horizontal_hotkey
        if not self._is_keyboard_hotkey_active(horizontal_hotkey, current_keys):
            self.horizontal_hotkey_active = False

        activation_hotkey = self._get_activation_hotkey()
        if not self._is_keyboard_hotkey_active(activation_hotkey, current_keys):
            with self._activation_state_lock:
                self._pressed_activation_sources["keyboard"] = False
            if self.activation_hotkey_active:
                self._handle_activation_release("keyboard")
            self.activation_hotkey_active = False

    def start(self):
        """启动键盘和鼠标监听器，Windows 下额外注册 win32 事件过滤器。"""
        kwargs = {}
        if platform.system() == "Windows":
            kwargs["win32_event_filter"] = self.win32_event_filter
            try:
                from FlowScroll.input.windows_mouse import WindowsMouseInput

                self._windows_mouse = WindowsMouseInput(self._on_raw_mouse_motion, self._finish_keyboard_replay)
            except Exception:
                logger.warning("Windows raw mouse input is unavailable", exc_info=True)

        try:
            event_filter = self.win32_keyboard_event_filter if self._windows_mouse is not None else None
            self.key_manager = KeyboardManager(self._on_key_press, self._on_key_release, event_filter)
            self.key_manager.start()
        except Exception as e:
            self.keyboard_hook_available = False
            logger.error(f"键盘钩子失败: {e}")

        try:
            self.mouse_listener = mouse.Listener(on_click=self.on_click, **kwargs)
            self.mouse_listener.start()
        except Exception as e:
            self.mouse_hook_available = False
            logger.error(f"鼠标钩子失败: {e}")

    def stop(self):
        with self._activation_state_lock:
            self._stopping = True
            self._cancel_pending_activation()
            hold = self._suppressed_hold
            if hold is not None and hold.timer is not None:
                hold.timer.cancel()
            self._suppressed_hold = None
            self._keyboard_replays.clear()
            self._set_active(False)
        if self.mouse_listener is not None:
            self.mouse_listener.stop()
        if self.key_manager is not None:
            self.key_manager.listener.stop()
        if self._windows_mouse is not None:
            self._windows_mouse.close()
            self._windows_mouse = None

    def _on_raw_mouse_motion(self, dx, dy, tick):
        with self._activation_state_lock:
            hold = self._suppressed_hold
            if hold is not None and not hold.consumed and not hold.timed_out:
                # Windows message ticks wrap every 49.7 days.
                if (tick - hold.start_tick) & 0x80000000:
                    return
                if time.monotonic() >= hold.deadline:
                    self._timeout_hold(hold)
                    return
                x_offset, y_offset = hold.offset
                hold.offset = (x_offset + dx, y_offset + dy)
                with STATE_LOCK:
                    dead_zone = cfg.dead_zone
                    horizontal = cfg.enable_horizontal
                if math.hypot(hold.offset[0] if horizontal else 0, hold.offset[1]) > dead_zone:
                    position = self._mouse_controller.position
                    if position is None:
                        self._timeout_hold(hold)
                        return
                    hold.consumed = True
                    if hold.timer is not None:
                        hold.timer.cancel()
                    if self.scroll_engine and self.scroll_engine._is_inertia_active():
                        self.scroll_engine.interrupt_inertia()
                    x, y = position
                    self._set_active(True, x, y, source=hold.source, offset=hold.offset, motion_tick=tick)
                return

            if (tick - self._motion_start_tick) & 0x80000000:
                return
            with STATE_LOCK:
                offset = runtime.virtual_mouse_offset
                if offset is not None:
                    runtime.virtual_mouse_offset = (offset[0] + dx, offset[1] + dy)

    def _new_replay_tag(self):
        self._hold_sequence = (self._hold_sequence + 1) & 0x7FFF
        return WINDOWS_INPUT_REPLAY_PREFIX | self._hold_sequence

    def _queue_replay(self, trigger, tag, *pressed):
        if isinstance(trigger, tuple):
            self._keyboard_replays[tag] = self._keyboard_replays.get(tag, 0) + len(pressed)
        self._windows_mouse.replay(trigger, tag, *pressed)

    def _finish_keyboard_replay(self, tag, count=1):
        with self._activation_state_lock:
            remaining = self._keyboard_replays.get(tag, 0) - count
            if remaining > 0:
                self._keyboard_replays[tag] = remaining
            else:
                self._keyboard_replays.pop(tag, None)

    def _start_suppressed_hold(self, trigger, tick, timeout, keys=frozenset()):
        hold = SuppressedHold(trigger, time.monotonic() + timeout, tick, self._new_replay_tag(), keys)
        hold.timer = Timer(timeout, self._timeout_hold, args=(hold,))
        hold.timer.daemon = True
        self._suppressed_hold = hold
        hold.timer.start()

    def _timeout_hold(self, hold):
        with self._activation_state_lock:
            if self._suppressed_hold is hold and not hold.consumed and not hold.timed_out:
                hold.timed_out = True
                self._queue_replay(hold.trigger, hold.replay_tag, True)

    def _release_suppressed_hold(self, hold):
        self._suppressed_hold = None
        if hold.timer is not None:
            hold.timer.cancel()
        if hold.consumed:
            if self.activation_input_source == hold.source:
                self._set_active(False)
        elif hold.timed_out:
            if hold.replayed_down and (hold.source == "mouse" or not self._keyboard_replays):
                return False
            # The queued down has not reached the hook. Preserve native event order.
            self._queue_replay(hold.trigger, hold.replay_tag, False)
        else:
            self._queue_replay(hold.trigger, hold.replay_tag, True, False)
        return True

    def _filter_keyboard_hold(self, message, data):
        """Decide native delivery before pynput dispatches its regular key callback."""
        pressed = message in (0x0100, 0x0104)
        trigger = (data.vkCode, data.scanCode, bool(data.flags & 1))
        with self._activation_state_lock:
            hold = self._suppressed_hold
            tag = data.dwExtraInfo or 0
            if tag & 0xFFFF0000 == WINDOWS_INPUT_REPLAY_PREFIX:
                self._finish_keyboard_replay(tag)
                if hold is not None and hold.source == "keyboard" and tag == hold.replay_tag and pressed:
                    hold.replayed_down = True
                return None if tag & 0x8000 else False
            if self._stopping:
                return False

            with STATE_LOCK:
                enabled = cfg.activation_mode == 1 and cfg.suppress_hold_input
                hotkey = cfg.activation_hotkey_hold
                timeout = cfg.hold_input_timeout_ms / 1000
                active = runtime.active
            keys = self._get_keyboard_hotkey_parts(normalize_hotkey_string(hotkey)) if enabled else set()
            keyboard_hold = hold is not None and hold.source == "keyboard"
            if not keys and not keyboard_hold and not self._keyboard_replays:
                self._windows_pressed_keys.clear()
                return None

            name = self.key_manager.win32_key_name(message, data.vkCode)
            if pressed and name:
                self._windows_pressed_keys[data.vkCode] = name
            elif not pressed:
                name = self._windows_pressed_keys.pop(data.vkCode, name)
            current_keys = self._windows_pressed_keys.values()

            if hold is not None and keyboard_hold:
                if trigger == hold.trigger:
                    if not pressed:
                        return self._release_suppressed_hold(hold)
                    return not hold.replayed_down
                if hold.consumed:
                    if not pressed and name in hold.keys and name not in current_keys:
                        hold.wheel_active = False
                        if self.activation_input_source == "keyboard":
                            self._set_active(False)
                    return None
                if pressed or (name in hold.keys and name not in current_keys):
                    # Preserve shortcuts such as Ctrl+A and the release order of a chord's modifiers.
                    self._timeout_hold(hold)

            if self._keyboard_replays:
                self._queue_replay(trigger, self._new_replay_tag() | 0x8000, pressed)
                return True
            if not pressed or hold is not None or not name or data.flags & 0x10:
                return None
            if not active and name in keys and keys.issubset(current_keys) and self.is_app_allowed_callback():
                self._start_suppressed_hold(trigger, data.time, timeout, frozenset(keys))
                return True
            return None

    def win32_keyboard_event_filter(self, message, data):
        if message not in (0x0100, 0x0101, 0x0104, 0x0105):
            return True
        swallow = self._filter_keyboard_hold(message, data)
        if swallow is True:
            self.key_manager.listener.suppress_event()
        return swallow is None

    def _filter_mouse_hold(self, native_button, pressed, data):
        """Return None for legacy handling, True to swallow, or False to pass straight through."""
        with self._activation_state_lock:
            hold = self._suppressed_hold
            tag = getattr(data, "dwExtraInfo", None) or 0
            if tag & 0xFFFF0000 == WINDOWS_INPUT_REPLAY_PREFIX:
                if hold is not None and tag == hold.replay_tag and pressed and hold.timed_out:
                    hold.replayed_down = True
                return False
            if self._stopping:
                return False
            if hold is not None and hold.trigger == native_button:
                if pressed:
                    return True
                return self._release_suppressed_hold(hold)

            if not pressed or hold is not None or getattr(data, "flags", 0) & 1:
                return None
            with STATE_LOCK:
                enabled = cfg.activation_mode == 1 and cfg.suppress_hold_input and not runtime.active
                timeout = cfg.hold_input_timeout_ms / 1000
            button = (
                mouse.Button.middle,
                self.mouse_hotkey_map.get("mouse_x1"),
                self.mouse_hotkey_map.get("mouse_x2"),
            )[native_button]
            if not enabled or button is None or button != self._get_activation_mouse_button():
                return None
            if not self.is_app_allowed_callback():
                return False
            self._start_suppressed_hold(native_button, data.time, timeout)
            return True

    def _filter_wheel_hold(self, data):
        if data.flags & LLMHF_INJECTED:
            return False
        delta = c_short(data.mouseData >> 16).value
        if not delta:
            return False

        with self._activation_state_lock:
            hold = self._suppressed_hold
            if self._stopping or hold is None or hold.timed_out:
                return False
            if (data.time - hold.start_tick) & 0x80000000:
                return False

            with STATE_LOCK:
                enabled = cfg.activation_mode == 1 and cfg.suppress_hold_input and cfg.hold_wheel_takeover
            if not enabled:
                return False

            if hold.consumed:
                if not hold.wheel_active:
                    return False
            else:
                if time.monotonic() >= hold.deadline:
                    self._timeout_hold(hold)
                    return False
                hold.consumed = True
                hold.wheel_active = True
                if hold.timer is not None:
                    hold.timer.cancel()
                if self.scroll_engine and self.scroll_engine._is_inertia_active():
                    self.scroll_engine.interrupt_inertia()

            self._windows_mouse.send_horizontal_wheel(-delta, hold.replay_tag)
            return True

    def win32_event_filter(self, msg, _data):
        """Windows 低级鼠标钩子过滤器：拦截中键事件以实现自定义激活行为。"""
        if self._windows_mouse is not None:
            if msg == WM_MOUSEWHEEL and self._filter_wheel_hold(_data):
                self.mouse_listener.suppress_event()
                return False
            native_button = None
            if msg in (0x0207, 0x0208):
                native_button = 0
            elif msg in (0x020B, 0x020C):
                native_button = _data.mouseData >> 16
            if native_button in (0, 1, 2):
                swallow = self._filter_mouse_hold(native_button, msg in (0x0207, 0x020B), _data)
                if swallow is True:
                    self.mouse_listener.suppress_event()
                if swallow is not None:
                    # Returning False skips the pynput callback without suppressing native delivery.
                    return False
        # WM_MBUTTONDOWN = 0x0207，WM_MBUTTONUP = 0x0208，WM_MBUTTONDBLCLK = 0x0209
        if msg in (0x0207, 0x0208, 0x0209):
            with self._activation_state_lock:
                if self._middle_replay_active:
                    # pynput 仍会为放行的重放事件调用 on_click；记录待忽略
                    # 的回调数量，避免短按重放再次进入激活逻辑。
                    self._replayed_middle_callbacks_pending += 1
                    return True

            # 惯性运行中，中键只用于打断惯性。
            if self.scroll_engine and self.scroll_engine._is_inertia_active():
                if msg == 0x0207:
                    self.scroll_engine.interrupt_inertia()
                if self.mouse_listener and hasattr(self.mouse_listener, "suppress_event"):
                    self.mouse_listener.suppress_event()
                return None

            if self.is_app_allowed_callback() and self._uses_default_middle_activation():
                with STATE_LOCK:
                    delayed_inactive = (
                        bool(cfg.activation_compat_mode) and int(cfg.activation_delay_ms) > 0 and not runtime.active
                    )

                if delayed_inactive:
                    pressed = msg == 0x0207
                    if pressed:
                        with self._activation_state_lock:
                            self._delayed_middle_press_can_replay = True
                            self._delayed_middle_press_activated = False

                    if msg != 0x0209:
                        x, y = self._mouse_controller.position
                        self.on_click(x, y, mouse.Button.middle, pressed)

                    should_replay = False
                    if msg == 0x0208:
                        with self._activation_state_lock:
                            should_replay = (
                                self._delayed_middle_press_can_replay and not self._delayed_middle_press_activated
                            )
                            self._delayed_middle_press_can_replay = False
                            self._delayed_middle_press_activated = False

                    if self.mouse_listener and hasattr(self.mouse_listener, "suppress_event"):
                        self.mouse_listener.suppress_event()

                    if should_replay:
                        self._replay_middle_click()
                    return None

                x, y = self._mouse_controller.position
                pressed = msg == 0x0207
                if msg != 0x0209:
                    self.on_click(x, y, mouse.Button.middle, pressed)

                if self.mouse_listener and hasattr(self.mouse_listener, "suppress_event"):
                    self.mouse_listener.suppress_event()
                return None
        return True

    def _replay_middle_click(self):
        """重放被延迟激活逻辑接管的原生中键短按。"""
        with self._activation_state_lock:
            self._middle_replay_active = True
        try:
            self._mouse_controller.click(mouse.Button.middle)
        finally:
            with self._activation_state_lock:
                self._middle_replay_active = False

    def on_click(self, x, y, button, pressed):
        """鼠标点击回调：惯性中任意点击打断；检查横向按钮和激活按钮。"""
        if button == mouse.Button.middle:
            with self._activation_state_lock:
                if self._replayed_middle_callbacks_pending > 0:
                    self._replayed_middle_callbacks_pending -= 1
                    return

        # 惯性运行中，任意鼠标点击都会打断惯性。
        if pressed and self.scroll_engine and self.scroll_engine._is_inertia_active():
            self.scroll_engine.interrupt_inertia()
            return

        if pressed and button in (mouse.Button.left, mouse.Button.right):
            with STATE_LOCK:
                active = runtime.active
            if active:
                self._set_active(False)
            return

        if pressed and button == self._get_horizontal_mouse_button():
            self.bridge.toggle_horizontal.emit()
            return

        activation_button = self._get_activation_mouse_button()
        if activation_button and button == activation_button:
            if pressed:
                self._handle_activation_press(x, y, "mouse")
            else:
                self._handle_activation_release("mouse")
            return
