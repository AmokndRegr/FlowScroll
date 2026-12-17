import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication

from FlowScroll.ui import overlay


def test_displacement_position_uses_physical_screen_bounds(monkeypatch):
    scaled = SimpleNamespace(geometry=lambda: QRect(-1600, 200, 800, 600), devicePixelRatio=lambda: 2.0)
    primary = SimpleNamespace(geometry=lambda: QRect(0, 0, 1920, 1080), devicePixelRatio=lambda: 1.0)
    monkeypatch.setattr(overlay.QApplication, "screens", lambda: [scaled, primary])

    # This point falls in a gap in Qt's logical desktop, but is inside the left display.
    assert overlay._nearest_screen_point(-600, 800) == (scaled, QPoint(-1100, 500))
    assert overlay._nearest_screen_point(-1601, 800) == (scaled, QPoint(-1600, 500))
    assert overlay._nearest_screen_point(-100, 10) == (primary, QPoint(0, 10))
    assert overlay._nearest_screen_point(2200, 1500) == (primary, QPoint(1919, 1079))


def test_hold_marker_tracks_effective_displacement_and_visibility(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(overlay, "OS_NAME", "Windows")
    get_speed = Mock(return_value=15)
    disable_rounding = Mock()
    windows = SimpleNamespace(get_mouse_pointer_speed=get_speed, disable_window_rounding=disable_rounding)
    monkeypatch.setitem(sys.modules, "FlowScroll.platform.windows", windows)
    monkeypatch.setattr(overlay.cfg, "activation_mode", 1)
    monkeypatch.setattr(overlay.cfg, "hide_overlay", False)
    monkeypatch.setattr(overlay.cfg, "enable_horizontal", False)
    monkeypatch.setattr(overlay.cfg, "dead_zone", 10)
    screen = app.primaryScreen()
    top_left = screen.geometry().topLeft()
    scale = screen.devicePixelRatio()
    origin = top_left + QPoint(60, 60)
    monkeypatch.setattr(overlay.runtime, "origin_pos", (origin.x(), origin.y()))
    monkeypatch.setattr(overlay.runtime, "active", True)
    monkeypatch.setattr(overlay.runtime, "virtual_mouse_offset", (100, 8))
    navigation = overlay.ResizableOverlay()
    marker = navigation._displacement_marker

    try:
        navigation.show_navigation()
        assert navigation.isVisible() and marker.isVisible()
        disable_rounding.assert_has_calls([call(int(navigation.winId())), call(int(marker.winId()))], any_order=True)
        disable_rounding.reset_mock()
        assert marker.windowFlags() & Qt.WindowTransparentForInput
        anchor_pos = navigation.pos()
        assert marker.pos() + QPoint(8, 8) == top_left + QPoint(round(60 / scale), round(72 / scale))
        assert not marker._outside_dead_zone

        overlay.runtime.virtual_mouse_offset = (100, 12)
        navigation._refresh_displacement()
        assert navigation.pos() == anchor_pos
        assert marker.pos() + QPoint(8, 8) == top_left + QPoint(round(60 / scale), round(78 / scale))
        assert marker._outside_dead_zone
        get_speed.assert_called_once()
        disable_rounding.assert_not_called()

        overlay.cfg.hide_overlay = True
        navigation._refresh_displacement()
        assert not navigation.isVisible() and not marker.isVisible()
        overlay.cfg.hide_overlay = False
        navigation._refresh_displacement()
        assert navigation.isVisible() and marker.isVisible()

        overlay.runtime.active = False
        navigation.hide_navigation()
        assert not navigation.isVisible() and not marker.isVisible()
        assert not navigation._displacement_timer.isActive()

        overlay.runtime.active = True
        overlay.cfg.activation_mode = 0
        navigation.show_navigation()
        assert navigation.isVisible() and not marker.isVisible()
        disable_rounding.assert_called_with(int(navigation.winId()))
    finally:
        navigation.hide_navigation()
        navigation.close()
