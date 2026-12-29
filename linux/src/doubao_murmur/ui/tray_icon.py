"""System tray / control surface.

GTK4 removed GtkStatusIcon and AyatanaAppIndicator3 needs GTK3 menus, so
the tray icon is implemented over raw DBus (StatusNotifierItem — see
sni_tray.py), which KDE Plasma and most other trays speak natively.

A small control window backs it up: it is the click target of the tray
icon, the fallback UI when no StatusNotifierWatcher is running (e.g. stock
GNOME), and what a second app launch brings up.
"""

from __future__ import annotations

import logging

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk

from doubao_murmur.app_state import AppState, LoginStatus
from doubao_murmur.config import RECORDING_MODE_HOLD, RECORDING_MODE_TOGGLE
from doubao_murmur.ui.sni_tray import SniTray

logger = logging.getLogger(__name__)

_APP_ICON = "com.doubao.Murmur"
_FALLBACK_ICON = "audio-input-microphone"


class TrayIcon:
    """System tray icon (SNI) plus control window."""

    def __init__(
        self,
        app_state: AppState,
        on_login_clicked,
        on_logout_clicked,
        on_quit_clicked,
        on_help_clicked=None,
        on_keyboard_clicked=None,
        on_overlay_reset_clicked=None,
        recording_mode=RECORDING_MODE_TOGGLE,
        on_recording_mode_changed=None,
        recognition_backends=(),  # (id, label) pairs
        recognition_backend=None,
        on_recognition_backend_changed=None,
        refine_text=False,
        on_refine_text_changed=None,  # (enabled: bool) -> bool, False refuses it
    ) -> None:
        self.app_state = app_state
        self._on_login_clicked = on_login_clicked
        self._on_logout_clicked = on_logout_clicked
        self._on_quit_clicked = on_quit_clicked
        self._on_help_clicked = on_help_clicked
        self._on_keyboard_clicked = on_keyboard_clicked
        self._on_overlay_reset_clicked = on_overlay_reset_clicked
        self._recording_mode = recording_mode
        self._on_recording_mode_changed = on_recording_mode_changed
        self._recognition_backends = recognition_backends
        self._recognition_backend = recognition_backend
        self._on_recognition_backend_changed = on_recognition_backend_changed
        self._refine_text = refine_text
        self._on_refine_text_changed = on_refine_text_changed
        self._sni: SniTray | None = None
        self._window: Gtk.Window | None = None
        self._status_label: Gtk.Label | None = None
        self._primary_button: Gtk.Button | None = None

    def start(self, show_window: bool) -> None:
        """Create the control window and (if possible) the tray icon.

        The window starts hidden unless show_window; launching the app again
        or clicking the tray icon presents it.
        """
        self._build_control_window()
        self._start_sni()
        self.app_state.connect(
            "login-status-changed", lambda *_: self._refresh()
        )
        self._refresh()
        if show_window:
            self._window.present()

    # -- tray icon -----------------------------------------------------------

    def _start_sni(self) -> None:
        try:
            tray = SniTray(
                item_id="doubao-murmur",
                title="Doubao Murmur",
                tooltip="豆包语音输入",
                icon_name=self._pick_icon(),
                on_activate=self.show_window,
            )
            if tray.start():
                self._sni = tray
        except Exception:
            logger.exception("Tray icon unavailable; control window only")

    @staticmethod
    def _pick_icon() -> str:
        """App icon if installed (Flatpak/system), generic mic otherwise."""
        try:
            display = Gdk.Display.get_default()
            if display:
                theme = Gtk.IconTheme.get_for_display(display)
                if theme.has_icon(_APP_ICON):
                    return _APP_ICON
        except Exception:
            pass
        return _FALLBACK_ICON

    def _menu_items(self) -> list[dict | None]:
        logged_in = self.app_state.login_status == LoginStatus.LOGGED_IN
        status_map = {
            LoginStatus.CHECKING: "⏳ 检查中...",
            LoginStatus.LOGGED_IN: "✅ 已登录",
            LoginStatus.NOT_LOGGED_IN: "❌ 未登录",
        }
        items: list[dict | None] = [
            {
                "label": status_map.get(self.app_state.login_status, "⏳"),
                "enabled": False,
            },
            None,
            {
                "label": "退出登录" if logged_in else "登录豆包",
                "callback": (
                    self._on_logout_clicked
                    if logged_in
                    else self._on_login_clicked
                ),
            },
            {"label": "控制面板", "callback": self.show_window},
        ]
        if self._on_overlay_reset_clicked:
            items.append(
                {
                    "label": "重置悬浮框位置",
                    "callback": self._on_overlay_reset_clicked,
                }
            )
        if self._on_keyboard_clicked:
            items.append(
                {"label": "⌨ 软键盘", "callback": self._on_keyboard_clicked}
            )
        if self._on_help_clicked:
            items.append({"label": "使用帮助", "callback": self._on_help_clicked})
        items.append(None)
        items.append({"label": "退出", "callback": self._on_quit_clicked})
        return items

    # -- control window --------------------------------------------------------

    def _build_control_window(self) -> None:
        self._window = Gtk.Window()
        self._window.set_title("Doubao Murmur")
        self._window.set_default_size(420, 280)
        self._window.set_resizable(False)
        self._window.connect("close-request", self._on_control_close)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)

        self._status_label = Gtk.Label()
        self._status_label.set_xalign(0)
        box.append(self._status_label)

        self._primary_button = Gtk.Button()
        self._primary_button.connect("clicked", self._on_primary_clicked)
        box.append(self._primary_button)

        mode_label = Gtk.Label(label="录音方式")
        mode_label.set_xalign(0)
        mode_label.set_margin_top(4)
        box.append(mode_label)

        toggle_mode = Gtk.CheckButton(
            label="按键切换（按一次开始，再按一次结束）"
        )
        hold_mode = Gtk.CheckButton(
            label="按住说话（按下开始，松开结束）"
        )
        hold_mode.set_group(toggle_mode)
        if self._recording_mode == RECORDING_MODE_HOLD:
            hold_mode.set_active(True)
        else:
            toggle_mode.set_active(True)
        toggle_mode.connect(
            "toggled", self._on_recording_mode_toggled, RECORDING_MODE_TOGGLE
        )
        hold_mode.connect(
            "toggled", self._on_recording_mode_toggled, RECORDING_MODE_HOLD
        )
        box.append(toggle_mode)
        box.append(hold_mode)

        backend_label = Gtk.Label(label="识别方式")
        backend_label.set_xalign(0)
        backend_label.set_margin_top(4)
        box.append(backend_label)

        group = None
        for backend_id, label in self._recognition_backends:
            button = Gtk.CheckButton(label=label)
            if group is None:
                group = button
            else:
                button.set_group(group)
            button.set_active(backend_id == self._recognition_backend)
            button.connect("toggled", self._on_recognition_backend_toggled, backend_id)
            box.append(button)

        if self._on_refine_text_changed:
            # The model's license requires this name wherever it is used.
            refine_button = Gtk.CheckButton(
                label="粘贴前去掉口水话和重复（S1-mini by Superwhisper 中文版，离线）"
            )
            refine_button.set_margin_top(4)
            refine_button.set_active(self._refine_text)
            refine_button.connect("toggled", self._on_refine_text_toggled)
            box.append(refine_button)

        if self._on_keyboard_clicked:
            keyboard_button = Gtk.Button(label="⌨ 软键盘")
            keyboard_button.connect(
                "clicked", lambda _: self._on_keyboard_clicked()
            )
            box.append(keyboard_button)

        if self._on_overlay_reset_clicked:
            reset_overlay_button = Gtk.Button(label="重置悬浮框位置")
            reset_overlay_button.connect(
                "clicked", lambda _: self._on_overlay_reset_clicked()
            )
            box.append(reset_overlay_button)

        if self._on_help_clicked:
            help_button = Gtk.Button(label="使用帮助")
            help_button.connect("clicked", lambda _: self._on_help_clicked())
            box.append(help_button)

        quit_button = Gtk.Button(label="退出")
        quit_button.connect("clicked", lambda _: self._on_quit_clicked())
        box.append(quit_button)

        self._window.set_child(box)

    def _refresh(self) -> None:
        """Sync tray menu and control window with the current state."""
        if self._sni:
            self._sni.set_menu(self._menu_items())

        status_map = {
            LoginStatus.CHECKING: "状态：检查中...",
            LoginStatus.LOGGED_IN: "状态：已登录",
            LoginStatus.NOT_LOGGED_IN: "状态：未登录",
        }
        if self._status_label:
            self._status_label.set_text(
                status_map.get(self.app_state.login_status, "状态：检查中...")
            )
        if self._primary_button:
            if self.app_state.login_status == LoginStatus.LOGGED_IN:
                self._primary_button.set_label("退出登录")
            else:
                self._primary_button.set_label("登录豆包")

    def _on_primary_clicked(self, _button) -> None:
        if self.app_state.login_status == LoginStatus.LOGGED_IN:
            self._on_logout_clicked()
        else:
            self._on_login_clicked()

    def _on_recording_mode_toggled(self, button, mode: str) -> None:
        if not button.get_active() or mode == self._recording_mode:
            return
        self._recording_mode = mode
        if self._on_recording_mode_changed:
            self._on_recording_mode_changed(mode)

    def _on_recognition_backend_toggled(self, button, backend: str) -> None:
        if not button.get_active() or backend == self._recognition_backend:
            return
        self._recognition_backend = backend
        if self._on_recognition_backend_changed:
            self._on_recognition_backend_changed(backend)

    def _on_refine_text_toggled(self, button) -> None:
        if not self._on_refine_text_changed(button.get_active()):
            button.set_active(False)

    def show_window(self) -> None:
        """Present the control window (tray click / app re-activation)."""
        if self._window:
            self._window.present()

    def _on_control_close(self, _window) -> bool:
        # Hide instead of quit — the app keeps running for the hotkey.
        # Quit via the tray menu or the window's 退出 button.
        self._window.set_visible(False)
        return True
