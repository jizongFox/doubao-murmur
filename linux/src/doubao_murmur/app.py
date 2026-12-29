"""Main GTK Application.

Orchestrates all components and manages the application lifecycle.
"""

from __future__ import annotations

import logging
from dataclasses import replace

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, Gtk

from doubao_murmur import refinement
from doubao_murmur.app_state import AppState, LoginStatus
from doubao_murmur.config import (
    RECOGNITION_BACKEND_DOUBAO,
    RECORDING_MODE_HOLD,
    load_settings,
    save_settings,
)
from doubao_murmur.doubao_recognition import DoubaoRecognitionSession
from doubao_murmur.gpu_recognition import GpuEngine
from doubao_murmur.hotkey.evdev_listener import EvdevListener
from doubao_murmur.hotkey.manager import HotkeyManager
from doubao_murmur.hotkey.x11_listener import X11KeyListener
from doubao_murmur.keyboard.keyboard_window import KeyboardWindow
from doubao_murmur.local_recognition import LocalModel
from doubao_murmur.params_store import ParamsStore
from doubao_murmur.paste.delivery import DeliveryOutcome, TextDelivery
from doubao_murmur.qwen_recognition import QwenEngine
from doubao_murmur.recognition import (
    RecognitionBackend,
    RecognitionCallbacks,
    RecognitionSession,
)
from doubao_murmur.streaming_recognition import StreamingEngine
from doubao_murmur.transcription import TranscriptionManager
from doubao_murmur.ui.login_window import LoginWindow
from doubao_murmur.ui.overlay import Overlay
from doubao_murmur.ui.tray_icon import TrayIcon

logger = logging.getLogger(__name__)


class DoubaoMurmurApp(Gtk.Application):
    """Main GTK Application."""

    def __init__(self) -> None:
        super().__init__(
            application_id="com.doubao.Murmur",
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self.app_state = AppState()
        self.settings = load_settings()
        self.login_window: LoginWindow | None = None
        self.overlay: Overlay | None = None
        self.tray_icon: TrayIcon | None = None
        self.hotkey_manager: HotkeyManager | None = None
        self.transcription_manager: TranscriptionManager | None = None
        self.keyboard: KeyboardWindow | None = None
        self.text_delivery: TextDelivery | None = None
        qwen, streaming = LocalModel(QwenEngine), LocalModel(StreamingEngine)
        gpu = LocalModel(GpuEngine)
        # The only list of recognition backends; the first is the fallback.
        self.backends = (
            RecognitionBackend(
                RECOGNITION_BACKEND_DOUBAO, "豆包在线识别（需要登录）",
                self._create_doubao_session, lambda: None,
            ),
            RecognitionBackend(
                "local", "本地识别：千问 Qwen3-ASR（更准，离线）",
                qwen.create_session, qwen.release,
            ),
            RecognitionBackend(
                "streaming", "本地流式识别：Zipformer（更快，离线）",
                streaming.create_session, streaming.release,
            ),
            RecognitionBackend(
                "gpu", "GPU 流式识别：千问 Qwen3-ASR 1.7B（最准，需 NVIDIA 显卡）",
                gpu.create_session, gpu.release,
            ),
        )
        self._setup_done = False

    def do_activate(self):
        if self._setup_done:
            # Second launch of the single-instance app: surface the
            # control window (it starts hidden when logged in).
            if self.tray_icon:
                self.tray_icon.show_window()
            return
        self._setup_done = True
        # None of our windows are Gtk.ApplicationWindows, so hold the
        # application alive explicitly; released in _quit().
        self.hold()
        self._setup_components()

    def _setup_components(self) -> None:
        # 1. Check for cached params
        if ParamsStore.load() is not None:
            self.app_state.login_status = LoginStatus.LOGGED_IN
            logger.info("Cached params found, skipping WebView")
        else:
            self.app_state.login_status = LoginStatus.NOT_LOGGED_IN

        # 2. Create overlay
        self.overlay = Overlay(self.app_state)

        # 3. Create transcription manager
        self.text_delivery = TextDelivery(on_result=self._on_delivery_complete)
        self.transcription_manager = TranscriptionManager(
            self.app_state, self._create_recognition_session
        )
        self.transcription_manager.on_paste = self._do_paste
        self.transcription_manager.on_copy = self._do_copy
        self.transcription_manager.on_overlay_show = self._show_overlay
        self.transcription_manager.on_overlay_hide = self._hide_overlay
        self.transcription_manager.on_cancel_enabled_changed = (
            self._on_cancel_enabled_changed
        )
        self.overlay.on_cancel = self.transcription_manager.handle_cancel
        self._apply_refinement()

        # 4. Create hotkey manager
        self.hotkey_manager = HotkeyManager(self.settings.recording_mode)
        self.hotkey_manager.on_toggle = self.transcription_manager.handle_toggle
        self.hotkey_manager.on_start = self.transcription_manager.handle_start
        self.hotkey_manager.on_stop = self.transcription_manager.handle_stop
        self.hotkey_manager.on_cancel = self.transcription_manager.handle_cancel
        self.hotkey_manager.on_keyboard = self._toggle_keyboard

        # Prefer the X11 listener: it sees both physical keys and
        # XTEST-injected ones (Steam Input desktop layouts inject
        # controller-mapped keys via XTEST, invisible to evdev).
        # Run evdev alongside X11: native Wayland windows bypass XRecord.
        # Keep both candidates: login-time availability is temporary, and the
        # manager owns retries and the X11/Wayland backend policy.
        x11 = X11KeyListener(
            on_record_press=self.hotkey_manager.trigger_record_press,
            on_record_release=self.hotkey_manager.trigger_record_release,
            on_escape=self.hotkey_manager.trigger_cancel,
            on_keyboard=self.hotkey_manager.trigger_keyboard,
        )
        evdev = EvdevListener(
            on_record_press=self.hotkey_manager.trigger_record_press,
            on_record_release=self.hotkey_manager.trigger_record_release,
            on_escape=self.hotkey_manager.trigger_cancel,
        )

        self.hotkey_manager.start(
            evdev_listener=evdev,
            x11_listener=x11,
        )

        # 5. Create on-screen keyboard (lazily shown via tray)
        self.keyboard = KeyboardWindow()

        # 6. Create tray icon
        self.tray_icon = TrayIcon(
            app_state=self.app_state,
            on_login_clicked=self._show_login,
            on_logout_clicked=self._do_logout,
            on_quit_clicked=self._quit,
            on_help_clicked=self._show_help,
            on_keyboard_clicked=self._toggle_keyboard,
            on_overlay_reset_clicked=self._reset_overlay_position,
            recording_mode=self.settings.recording_mode,
            on_recording_mode_changed=self._set_recording_mode,
            recognition_backends=[(b.id, b.label) for b in self.backends],
            recognition_backend=self._selected_backend().id,
            on_recognition_backend_changed=self._set_recognition_backend,
            refine_text=self.settings.refine_text,
            on_refine_text_changed=self._set_refine_text,
        )
        # Pop up only when user action is required: Doubao selected, not logged in.
        self.tray_icon.start(show_window=(
            self._selected_backend().id == RECOGNITION_BACKEND_DOUBAO
            and self.app_state.login_status != LoginStatus.LOGGED_IN
        ))

        logger.info(
            "All components initialized (recording mode=%s, backend=%s)",
            self.settings.recording_mode, self._selected_backend().id,
        )

    def _selected_backend(self) -> RecognitionBackend:
        """The saved choice, or the first backend when it names none of them."""
        return next(
            (b for b in self.backends if b.id == self.settings.recognition_backend),
            self.backends[0],
        )

    def _create_recognition_session(
        self, callbacks: RecognitionCallbacks
    ) -> RecognitionSession | None:
        return self._selected_backend().create_session(callbacks)

    def _create_doubao_session(
        self, callbacks: RecognitionCallbacks
    ) -> RecognitionSession | None:
        """Check the Doubao login before connecting; prompt for it when missing."""
        if self.app_state.login_status != LoginStatus.LOGGED_IN:
            self._show_login()
            return None
        cached_params = ParamsStore.load()
        if cached_params is None and not (self.login_window and self.login_window.is_active):
            self._on_login_required()
            self._show_login()
            return None
        return DoubaoRecognitionSession(
            callbacks,
            cached_params=cached_params,
            extract_params=self._extract_params,
            save_params=self._save_params,
            on_auth_expired=self._on_auth_expired,
        )

    def _reset_overlay_position(self) -> None:
        if self.overlay:
            self.overlay.reset_position()

    def _set_recording_mode(self, mode: str) -> None:
        if self.hotkey_manager:
            self.hotkey_manager.set_recording_mode(mode)
        self._update_settings(recording_mode=mode)

    def _set_recognition_backend(self, backend_id: str) -> None:
        previous = self._selected_backend()
        self._update_settings(recognition_backend=backend_id)
        if self._selected_backend() is not previous:
            previous.release()

    def _set_refine_text(self, enabled: bool) -> bool:
        if enabled and not refinement.is_available():
            dialog = Gtk.MessageDialog(
                transient_for=None,
                modal=True,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text="整理文字不可用",
            )
            dialog.set_property(
                "secondary-text",
                "需要 llama.cpp 和整理模型：\n"
                "sudo apt install llama.cpp-tools\n"
                "在源码的 linux 目录运行 make refine-model",
            )
            dialog.connect("response", lambda d, _: d.destroy())
            dialog.present()
            return False
        self._update_settings(refine_text=enabled)
        self._apply_refinement()
        return True

    def _apply_refinement(self) -> None:
        self.transcription_manager.refine = (
            refinement.refine_text if self.settings.refine_text else None
        )

    def _update_settings(self, **changes) -> None:
        self.settings = replace(self.settings, **changes)
        try:
            save_settings(self.settings)
        except OSError as e:
            logger.error("Could not save settings: %s", e)

    def _toggle_keyboard(self) -> None:
        if not self.keyboard:
            return
        if not self.keyboard.available():
            dialog = Gtk.MessageDialog(
                transient_for=None,
                modal=True,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text="软键盘不可用",
            )
            dialog.set_property(
                "secondary-text",
                "需要 xdotool 才能把按键输入到其他窗口。\n"
                "sudo pacman -S xdotool",
            )
            dialog.connect("response", lambda d, _: d.destroy())
            dialog.present()
            return
        self.keyboard.toggle()

    def _show_login(self) -> None:
        if not LoginWindow.is_available():
            dialog = Gtk.MessageDialog(
                transient_for=None,
                modal=True,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text="WebKitGTK 不可用",
            )
            dialog.set_property(
                "secondary-text",
                "需要 GTK4 版 WebKitGTK 6。Ubuntu 请启用官方更新源后安装：\n"
                "sudo apt install gir1.2-webkit-6.0\n"
                "其他发行版请参考 Linux README。",
            )
            dialog.connect("response", lambda d, _: d.destroy())
            dialog.present()
            return

        if not self.login_window:
            self._create_login_window()
        self.login_window.show()

    def _create_login_window(self) -> None:
        self.login_window = LoginWindow(
            on_params_ready=self._accept_login,
            on_login_failed=self._on_login_failed,
            on_login_required=self._on_login_required,
            on_destroy=self._on_login_window_destroyed,
        )

    def _accept_login(self, params, nickname: str | None) -> bool:
        if not self._save_params(params):
            self._on_login_failed("无法保存登录凭证，请重试")
            return False
        self.app_state.error_message = None
        self.app_state.login_status = LoginStatus.LOGGED_IN
        logger.info("Doubao login accepted")
        return True

    @staticmethod
    def _save_params(params) -> bool:
        try:
            return ParamsStore.save(params)
        except Exception as e:
            logger.error("Could not save login credentials: %s", e)
            return False

    def _on_login_failed(self, message="无法获取登录参数，请重试") -> None:
        self.app_state.login_status = LoginStatus.NOT_LOGGED_IN
        self.app_state.error_message = message
        dialog = Gtk.MessageDialog(
            transient_for=None, modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK, text=message,
        )
        dialog.connect("response", lambda d, _: d.destroy())
        dialog.present()

    def _on_login_required(self) -> None:
        self.app_state.login_status = LoginStatus.NOT_LOGGED_IN

    def _on_login_window_destroyed(self, window) -> None:
        if self.login_window is window:
            self.login_window = None

    def _extract_params(self, callback) -> None:
        """Retrieve params; the Doubao session decides whether to save them."""
        if self.login_window and self.login_window.is_active:
            self.login_window.extract_params_async(callback)
        else:
            callback(None)

    def _do_paste(self, text: str) -> None:
        """Submit delivery; recording cleanup must not wait for desktop tools."""
        if self.text_delivery:
            self.text_delivery.submit(text)

    def _do_copy(self, text: str) -> None:
        """Rescue interrupted speech without injecting a paste keystroke."""
        if self.text_delivery:
            self.text_delivery.submit(text, paste=False)

    def _on_delivery_complete(self, outcome: DeliveryOutcome) -> None:
        # Notifications do not take focus from the paste target or overwrite
        # recording state: another recording may already be underway.
        if outcome == DeliveryOutcome.PASTE_REQUESTED:
            logger.info("Text copied and paste keystroke requested")
            return
        if outcome == DeliveryOutcome.COPIED:
            message = "已识别的文字已复制到剪贴板，可手动粘贴（终端使用 Ctrl+Shift+V）。"
        elif outcome == DeliveryOutcome.COPIED_ONLY:
            message = "文字已复制，但无法自动粘贴。请手动粘贴（终端使用 Ctrl+Shift+V）。"
        else:
            message = "无法复制识别结果，未发送粘贴按键。请检查剪贴板工具后重试。"
        logger.warning(message)
        notification = Gio.Notification.new("语音输入结果")
        notification.set_body(message)
        self.send_notification("text-delivery", notification)

    def _show_overlay(self) -> None:
        if self.overlay:
            self.overlay.show()

    def _hide_overlay(self) -> None:
        if self.overlay:
            self.overlay.hide()

    def _on_cancel_enabled_changed(self, enabled: bool) -> None:
        if self.hotkey_manager:
            self.hotkey_manager.set_cancel_enabled(enabled)

    def _on_auth_expired(self) -> None:
        """Show re-login dialog."""
        self.app_state.login_status = LoginStatus.NOT_LOGGED_IN
        dialog = Gtk.MessageDialog(
            transient_for=None,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.YES_NO,
            text="认证已过期",
        )
        dialog.set_property(
            "secondary-text", "豆包登录凭证已失效，是否重新登录？"
        )
        dialog.connect("response", self._on_relogin_response)
        dialog.present()

    def _on_relogin_response(self, dialog, response) -> None:
        dialog.destroy()
        if response == Gtk.ResponseType.YES:
            self._show_login()

    def _do_logout(self) -> None:
        ParamsStore.clear()
        self.app_state.login_status = LoginStatus.NOT_LOGGED_IN
        self.app_state.error_message = None
        if not self.login_window and LoginWindow.is_available():
            self._create_login_window()
        if self.login_window:
            self.login_window.logout()

    def _show_help(self) -> None:
        if self.settings.recording_mode == RECORDING_MODE_HOLD:
            recording_help = "按住右 Alt 开始录音，松开后结束"
            hotkey_help = "  右 Alt 键：按住说话，松开结束"
        else:
            recording_help = "按一次右 Alt 开始，再按一次结束"
            hotkey_help = "  右 Alt 键：切换录音"
        dialog = Gtk.MessageDialog(
            transient_for=None,
            modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK,
            text="使用帮助",
        )
        dialog.set_property(
            "secondary-text",
            f"1. 将光标放到输入框，{recording_help}\n"
            "2. 说话时文字会实时显示\n"
            "3. 结束后文字会自动粘贴到输入框\n\n"
            "按 ESC 键可取消当前录音\n\n"
            "快捷键：\n"
            f"{hotkey_help}\n"
            "  ESC 键：取消录音\n"
            "  Ctrl + Super + Shift：显示 / 隐藏软键盘",
        )
        dialog.connect("response", lambda d, _: d.destroy())
        dialog.present()

    def _quit(self) -> None:
        """Clean shutdown."""
        if self.text_delivery:
            self.text_delivery.close()
        if self.login_window:
            self.login_window.destroy()
        if self.transcription_manager:
            self.transcription_manager.handle_cancel()
        for backend in self.backends:
            backend.release()
        if self.hotkey_manager:
            self.hotkey_manager.stop()
        self.release()
        self.quit()
