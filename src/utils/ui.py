from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
import uuid
from pathlib import Path

from utils import motion, icons, splash, theme_runtime, theme_styles
from utils.theme_editor import ThemeEditor
from utils.app_paths import (
    DATA_DIR_ENV,
    get_app_dir,
    get_data_dir,
    get_default_data_dir,
    get_preferred_data_dir,
    get_resource_path,
    set_preferred_data_dir,
)
from utils.version import APP_VERSION

_ROOT_DIR = get_app_dir()
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

import psutil

from PySide6.QtCore import (
    QEvent, QObject, QPoint, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QAction, QColor, QCursor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath,
    QKeySequence, QPixmap, QPolygon, QRegion, QShortcut, QTextCharFormat,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox,
    QComboBox, QDialog, QFileDialog, QFrame,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMenu,
    QMessageBox, QPushButton, QRadioButton, QScrollArea,
    QSizeGrip, QSizePolicy, QDoubleSpinBox, QSpinBox, QStackedWidget, QSystemTrayIcon,
    QTabWidget, QTextEdit, QTreeWidget, QTreeWidgetItem,
    QToolButton, QVBoxLayout, QWidget,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem,
)
from shiboken6 import isValid

from classes import (
    AccountDataError,
    AccountPasswordError,
    HardwareAccountDecryptionError,
    PasswordRequiredError,
    RobloxAccountManager,
)
from classes.encryption import EncryptionConfig
from classes.operation_result import OperationResult, ensure_result
from classes.roblox_api import RobloxAPI

import features.account_actions as actions
import features.account_backup as account_backup
import features.account_creator as account_creator_mod
import features.auto_rejoin as ar
import features.account_filter as account_filter
import features.account_order as account_order
import features.app_login as app_login_mod
import features.avatars as avatars
import features.cookie_validator as cookie_validator_mod
import features.chromium as chromium_mod
import features.diagnostics as diagnostics
import features.favorites as favorites_mod
import features.groups as groups
import features.category_layout as category_layout
import features.game_selector as game_selector_mod
import features.headless_manager as headless_manager_mod
import features.presence as presence_mod
import features.private_servers as private_servers_mod
import features.roblox_downloader as roblox_downloader_mod
import features.roblox_plus as roblox_plus_mod
import features.roblox_settings as roblox_settings_mod
import features.updater as updater_mod
import features.websocket_server as ws_mod
import features.window_grid as window_grid_mod
import features.window_renamer as window_renamer_mod
import features.windows_startup as windows_startup_mod


class _DragDropFilter(QObject):
    reorder_requested = Signal(object, int) # (list of dragged rows, insert_before_row)
    HOLD_MS = 200 # short hold that starts a drag on any row (ms)
    CANCEL_PX = 8 # pixel slop before hold is cancelled

    def __init__(self, list_widget: "QListWidget", get_avatar=None, parent=None):
        super().__init__(parent)
        self._list = list_widget
        self._get_avatar = get_avatar # Callable[[str], QPixmap|None] | None

        self._press_pos = QPoint()
        self._press_row = -1
        self._username = ""
        self._press_rows: list[int] = [] # rows to drag, the selection when the press landed on it
        self._press_on_selection = False

        self._hold_timer = QTimer(self)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.timeout.connect(self._on_hold_confirmed)

        self._dragging = False
        self._drag_row = -1
        self._drag_rows: list[int] = []
        self._drop_row = -1 # insert-before index (0 = top)

        self._float_win: QFrame | None = None # floating window with username + avatar
        self._viewport = list_widget.viewport() # avoid calling viewport() on a deleted C++ object at teardown

        self._indicator = QFrame(self._viewport)
        self._indicator.setFixedHeight(2)
        theme_runtime.bind_style(self._indicator, f'background: {theme_styles.FG_ACCENT}; border: none;')
        self._indicator.hide()

    def eventFilter(self, obj, event):
        if obj is not self._viewport:
            return False
        t = event.type()
        if t == QEvent.Type.MouseButtonPress:
            return self._on_press(event)
        if t == QEvent.Type.MouseMove:
            return self._on_move(event)
        if t == QEvent.Type.MouseButtonRelease:
            return self._on_release(event)
        return False

    def _on_press(self, event) -> bool:
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        local_pos = event.position().toPoint()
        item = self._list.itemAt(local_pos)
        if item is None:
            return False
        username = item.data(Qt.ItemDataRole.UserRole)
        if not username:
            return False
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            return False  # Ctrl / Shift clicks only change the selection
        self._press_pos = event.globalPosition().toPoint()
        self._press_row = self._list.row(item)
        self._username = username
        selected = sorted(
            self._list.row(it) for it in self._list.selectedItems()
            if it.data(Qt.ItemDataRole.UserRole)
        )
        self._press_on_selection = self._press_row in selected
        self._press_rows = selected if self._press_on_selection else [self._press_row]
        self._hold_timer.start(self.HOLD_MS)
        return False

    def _start_drag(self) -> None:
        self._hold_timer.stop()
        self._dragging = True
        self._drag_row = self._press_row
        self._drag_rows = list(self._press_rows) or [self._press_row]
        self._drop_row = self._press_row

        # keep every dragged account highlighted
        self._list.clearSelection()
        for row in self._drag_rows:
            it = self._list.item(row)
            if it is not None:
                it.setSelected(True)

        extra = len(self._drag_rows) - 1
        label = self._username if extra <= 0 else f"{self._username}  +{extra} more"
        self._create_float(label, QCursor.pos())
        if self._get_avatar:
            pix = self._get_avatar(self._username)
            if pix and not pix.isNull():
                self.update_float_avatar(pix)

        self._list.setCursor(Qt.CursorShape.ClosedHandCursor)

    def _on_hold_confirmed(self):
        self._start_drag()

    def _on_move(self, event) -> bool:
        gpos = event.globalPosition().toPoint()

        if not self._dragging:
            if not self._hold_timer.isActive() or self._press_pos.isNull():
                return False
            if (gpos - self._press_pos).manhattanLength() <= self.CANCEL_PX:
                return False
            if not self._press_on_selection:
                self._hold_timer.stop()  # a quick move on an unselected row selects, as before
                return False
            self._start_drag()

        if self._float_win: # Move floating window
            self._float_win.move(gpos.x() + 4, gpos.y() + 4)

        self._drop_row = self._compute_drop_row(event.position().toPoint()) # compute drop-before row from local pos
        self._show_indicator(self._drop_row)
        return True # consume during drag

    def _on_release(self, event) -> bool:
        self._hold_timer.stop()

        if not self._dragging:
            return False

        self._dragging = False
        self._list.unsetCursor()

        if self._float_win:
            self._float_win.hide()
        self._indicator.hide()

        rows = list(self._drag_rows)
        to_row = self._drop_row
        if (event.globalPosition().toPoint() - self._press_pos).manhattanLength() <= self.CANCEL_PX:
            # held a moment without moving: that was a click, select just that row
            to_row = -1
            item = self._list.item(self._press_row)
            if item is not None:
                self._list.clearSelection()
                self._list.setCurrentItem(item)
                item.setSelected(True)

        self._drag_row = -1
        self._drag_rows = []
        self._drop_row = -1

        unchanged = len(rows) == 1 and to_row in (rows[0], rows[0] + 1)
        if to_row >= 0 and rows and not unchanged:
            self.reorder_requested.emit(rows, to_row)

        return True

    def _create_float(self, username: str, initial_pos: "QPoint | None" = None):
        if self._float_win:
            self._float_win.hide()
            self._float_win.deleteLater()

        win = QFrame(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        theme_runtime.bind_style(win, f"""
            QFrame {{ background: {theme_styles.PRESSED}; border: 1px solid {theme_styles.HOVER}; border-radius: 6px; }}
            QLabel {{ background: transparent; color: {theme_styles.TEXT}; }}
            """)

        h = QHBoxLayout(win)
        h.setContentsMargins(8, 6, 12, 6)
        h.setSpacing(8)

        # Avatar slot
        av_lbl = QLabel()
        av_lbl.setFixedSize(22, 22)
        av_lbl.setAlignment(
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter
        )
        theme_runtime.bind_style(av_lbl, f'background: {theme_styles.SELECT}; border-radius: 11px;')
        h.addWidget(av_lbl)
        self._float_av = av_lbl

        name = QLabel(username)
        theme_runtime.bind_style(name, 'font-size: 12px; font-weight: 600;')
        h.addWidget(name)

        win.adjustSize()
        if initial_pos is not None:
            win.move(initial_pos.x() + 4, initial_pos.y() + 4)
        self._float_win = win
        win.show()

    def update_float_avatar(self, pixmap: "QPixmap"):
        if self._float_win and self._float_av:
            scaled = pixmap.scaled(
                22, 22,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._float_av.setPixmap(scaled)
            theme_runtime.bind_style(self._float_av, 'background: transparent;')


    def _compute_drop_row(self, local_pos) -> int:
        count = self._list.count()
        if count == 0:
            return 0

        for row in range(count):
            item = self._list.item(row)
            if item is None:
                continue
            rect = self._list.visualItemRect(item)
            mid = rect.top() + rect.height() // 2
            if local_pos.y() < mid:
                return row

        return count # below last item

    def _show_indicator(self, insert_before: int):
        count = self._list.count()
        if count == 0:
            self._indicator.hide()
            return

        if insert_before <= 0:
            rect = self._list.visualItemRect(self._list.item(0))
            y = rect.top()
        elif insert_before >= count:
            rect = self._list.visualItemRect(self._list.item(count - 1))
            y = rect.bottom()
        else:
            rect = self._list.visualItemRect(self._list.item(insert_before))
            y = rect.top()

        w = self._list.viewport().width()
        self._indicator.setGeometry(0, y - 1, w, 2)
        self._indicator.raise_()
        self._indicator.show()

    def abort(self):
        self._hold_timer.stop()
        self._dragging = False
        self._drag_row = -1
        self._drag_rows = []
        self._drop_row = -1
        self._list.unsetCursor()
        if self._float_win:
            self._float_win.hide()
            self._float_win.deleteLater()
            self._float_win = None
        self._indicator.hide()

    def cleanup(self):
        self.abort()


class _NavDragFilter(QObject):
    reorder_requested = Signal(str, object) # (dragged label, insert-before label or None for the end)
    HOLD_MS = 350
    CANCEL_PX = 8

    def __init__(self, panel: QWidget, get_buttons, parent=None):
        super().__init__(parent)
        self._panel = panel
        self._get_buttons = get_buttons # Callable[[], list[QPushButton]] in visible order
        self._button: QPushButton | None = None
        self._press_pos = QPoint()
        self._press_on_current = False
        self._dragging = False
        self._before: str | None = None
        self._float_win: QFrame | None = None

        self._hold_timer = QTimer(self)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.timeout.connect(self._start_drag)

        self._indicator = QFrame(panel)
        self._indicator.setFixedHeight(2)
        theme_runtime.bind_style(self._indicator, f'background: {theme_styles.FG_ACCENT}; border: none;')
        self._indicator.hide()

    def eventFilter(self, obj, event):
        if not isinstance(obj, QPushButton):
            return False
        t = event.type()
        if t == QEvent.Type.MouseButtonPress:
            return self._on_press(obj, event)
        if t == QEvent.Type.MouseMove and obj is self._button:
            return self._on_move(event)
        if t == QEvent.Type.MouseButtonRelease and obj is self._button:
            return self._on_release(event)
        return False

    def _on_press(self, button: QPushButton, event) -> bool:
        if event.button() != Qt.MouseButton.LeftButton or event.modifiers() != Qt.KeyboardModifier.NoModifier:
            return False
        self._button = button
        self._press_pos = event.globalPosition().toPoint()
        self._press_on_current = button.isChecked()
        self._hold_timer.start(self.HOLD_MS)
        return False

    def _start_drag(self) -> None:
        self._hold_timer.stop()
        button = self._button
        if button is None or self._dragging:
            return
        self._dragging = True
        self._before = None
        button.setDown(False)
        button.setCursor(Qt.CursorShape.ClosedHandCursor)
        self._create_float(button, QCursor.pos())

    def _on_move(self, event) -> bool:
        gpos = event.globalPosition().toPoint()
        if not self._dragging:
            if not self._hold_timer.isActive():
                return False
            if (gpos - self._press_pos).manhattanLength() <= self.CANCEL_PX:
                return False
            if not self._press_on_current:
                self._hold_timer.stop()  # moved before the hold finished, stay a normal button press
                return False
            self._start_drag()
        if self._float_win:
            self._float_win.move(gpos.x() + 4, gpos.y() + 4)
        self._before = self._compute_before(gpos)
        self._show_indicator(self._before)
        return True

    def _on_release(self, event) -> bool:
        self._hold_timer.stop()
        button = self._button
        if not self._dragging:
            return False
        moved = (event.globalPosition().toPoint() - self._press_pos).manhattanLength() > self.CANCEL_PX
        before = self._before
        self.abort()
        if button is not None:
            if not moved:
                button.click()  # held still: that was a click
            else:
                self.reorder_requested.emit(button.text(), before)
        return True

    def _compute_before(self, gpos: QPoint) -> str | None:
        for b in self._get_buttons():
            top = b.mapToGlobal(QPoint(0, 0)).y()
            if gpos.y() < top + b.height() // 2:
                return b.text()
        return None

    def _show_indicator(self, before: str | None) -> None:
        buttons = self._get_buttons()
        if not buttons:
            self._indicator.hide()
            return
        target = next((b for b in buttons if b.text() == before), None)
        ref = target or buttons[-1]
        pos = ref.mapTo(self._panel, QPoint(0, 0))
        y = pos.y() - 6 if target is not None else pos.y() + ref.height() + 4
        self._indicator.setGeometry(pos.x(), y, ref.width(), 2)
        self._indicator.raise_()
        self._indicator.show()

    def _create_float(self, button: QPushButton, initial_pos: QPoint) -> None:
        win = QFrame(
            None,
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint,
        )
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        theme_runtime.bind_style(win, f"""
            QFrame {{ background: {theme_styles.PRESSED}; border: 1px solid {theme_styles.HOVER}; border-radius: 6px; }}
            QLabel {{ background: transparent; color: {theme_styles.TEXT}; }}
            """)
        h = QHBoxLayout(win)
        h.setContentsMargins(8, 6, 12, 6)
        h.setSpacing(8)
        icon_lbl = QLabel()
        icon_lbl.setPixmap(button.icon().pixmap(icons.ICON_SIZE, icons.ICON_SIZE))
        h.addWidget(icon_lbl)
        name = QLabel(button.text())
        theme_runtime.bind_style(name, 'font-size: 12px; font-weight: 600;')
        h.addWidget(name)
        win.adjustSize()
        win.move(initial_pos.x() + 4, initial_pos.y() + 4)
        self._float_win = win
        win.show()

    def abort(self) -> None:
        self._hold_timer.stop()
        self._dragging = False
        if self._button is not None:
            self._button.unsetCursor()
            self._button.setDown(False)
        self._button = None
        self._before = None
        if self._float_win:
            self._float_win.hide()
            self._float_win.deleteLater()
            self._float_win = None
        self._indicator.hide()


class _ActionComboBox(QComboBox):
    action_requested = Signal()

    def __init__(self, action_text, parent=None):
        super().__init__(parent)
        self._action_menu = QMenu(self)
        self._action_menu.addAction(action_text, self.action_requested.emit)
        self._action_menu.aboutToHide.connect(self._menu_hidden)
        self._menu_hidden_at = 0.0

    def _menu_hidden(self):
        self._menu_hidden_at = time.monotonic()

    def showPopup(self):
        if self._action_menu.isVisible():
            self._action_menu.hide()
            return
        if time.monotonic() - self._menu_hidden_at < 0.2:
            return
        menu_width = self._action_menu.sizeHint().width()
        menu_x = max(0, self.width() - menu_width)
        self._action_menu.popup(self.mapToGlobal(QPoint(menu_x, self.height())))


# Thread to Qt signal bridge
class _Bridge(QObject):
    account_added = Signal(object) # OperationResult from add-account worker
    account_creator_done = Signal(bool, str) # (success, summary) from account creator
    game_name_ready = Signal(str) # display text for current-place label
    launch_done = Signal(object) # OperationResult from any join/launch worker
    avatar_ready = Signal(str, object) # (username, image_bytes) from avatar worker
    rejoin_status = Signal(str, str) # (account, status_str) from rejoin worker
    afk_tooltip = Signal(str, int, int) # (message, x, y) pass None to hide
    mr_download_done = Signal(bool) # (success) from download_handle64 worker
    shortcut_toggle_done = Signal(str, bool, object) # (kind, enabled, OperationResult) from a shortcut worker
    chromium_progress = Signal(int, str) # (percent 0-100, label text) from chromium download
    chromium_done = Signal(object) # OperationResult from Chromium download
    chromium_status = Signal(object) # OperationResult from latest build check
    roblox_download_progress = Signal(int, str) # (percent 0-100, current operation)
    roblox_download_done = Signal(bool, str, str) # (success, result_type, message)
    presence_update = Signal(object) # set[str] of online usernames
    plus_status_done = Signal(object) # usernames whose plus status changed
    cookie_validated = Signal(str, str) # (username, status) from validator worker
    cookie_check_done = Signal(object) # (usernames, start time) from a manual cookie check
    update_available = Signal(str) # (latest_version) from update check worker
    update_check_finished = Signal(object) # OperationResult from a manual update check
    update_progress = Signal(int) # (pct 0-100) from auto download worker
    update_done = Signal(bool, str) # (success, error_msg) from auto download worker
    join_place_resolved = Signal(object) # dict payload from Place ID resolution worker
    recent_game_saved = Signal() # a recent-game entry was written and needs a list refresh
    headless_update = Signal(object) # list[dict] of running Roblox processes from Headless Manager scan
    headless_avatar_ready = Signal(object, object) # (row key, image_bytes) from Headless Manager avatar worker
    roblox_settings_loaded = Signal(object) # OperationResult from Roblox settings load
    roblox_settings_applied = Signal(object) # OperationResult from Roblox settings apply
    roblox_settings_auto_applied = Signal(object) # OperationResult from Roblox settings Auto Apply
    roblox_settings_path_changed = Signal(object)
    console_wakeup = Signal()


SKIPPED_UPDATE_SETTING = "skipped_update_version"
class _FloatingTooltip(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.ToolTip |
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        self._label = QLabel("", self)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._size_percent = 100
        self.set_size_percent(self._size_percent)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._label)

        self._update_timer = QTimer(self)
        self._update_timer.setInterval(150)
        self._update_timer.timeout.connect(self._follow_cursor)

        self.hide()

    def set_size_percent(self, size_percent: int):
        self._size_percent = max(50, min(200, int(size_percent)))
        scale = self._size_percent / 100
        font_size = max(8, round(11 * scale))
        vertical_padding = max(3, round(5 * scale))
        horizontal_padding = max(6, round(12 * scale))
        theme_runtime.bind_style(self._label, f"""
            QLabel {{ color: {theme_styles.TEXT}; background-color: {theme_styles.PANEL}; border: 1px solid {theme_styles.LINE}; border-radius: 4px; padding: {vertical_padding}px {horizontal_padding}px; font-size: {font_size}px; font-weight: bold; }}
            """)
        self.adjustSize()

    def show_message(self, message: str, _x: int, _y: int):
        if not message:
            self._update_timer.stop()
            super().hide()
            return
        self._label.setText(message)
        self.adjustSize()
        cursor = QCursor.pos()
        self._place_at(cursor.x(), cursor.y())
        super().show()
        self._update_timer.start()

    def hide(self):
        self._update_timer.stop()
        super().hide()

    def _place_at(self, x: int, y: int):
        sx, sy = x + 5, y + 5
        screen = QApplication.screenAt(QPoint(x, y)) or QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            sx = min(sx, geo.right()  - self.width()  - 8)
            sy = min(sy, geo.bottom() - self.height() - 8)
            sx = max(sx, geo.left() + 8)
            sy = max(sy, geo.top()  + 8)
        self.move(sx, sy)

    def _follow_cursor(self):
        if not self.isVisible():
            self._update_timer.stop()
            return
        cursor = QCursor.pos()
        self._place_at(cursor.x(), cursor.y())

class _HotkeyCaptureButton(QPushButton):
    recording_started = Signal()
    recording_canceled = Signal()
    sequence_changed = Signal(str)

    _MODIFIER_KEYS = {
        Qt.Key.Key_Control,
        Qt.Key.Key_Shift,
        Qt.Key.Key_Alt,
        Qt.Key.Key_Meta,
    }

    def __init__(self, sequence: str, parent=None):
        super().__init__(parent)
        self._sequence = sequence or window_grid_mod.DEFAULT_HOTKEY
        self._recording = False
        self._pending_sequence = ""
        self._pending_key = 0
        self.setText(self._sequence)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.clicked.connect(self._begin_recording)

    def set_sequence(self, sequence: str) -> None:
        self._sequence = sequence or window_grid_mod.DEFAULT_HOTKEY
        if not self._recording:
            self.setText(self._sequence)

    def _begin_recording(self) -> None:
        if self._recording:
            return
        self._recording = True
        self._pending_sequence = ""
        self._pending_key = 0
        self.setText("Recording...")
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self.grabKeyboard()
        self.recording_started.emit()

    def _finish_recording(self) -> None:
        sequence = self._pending_sequence
        self._recording = False
        self._pending_sequence = ""
        self._pending_key = 0
        self.releaseKeyboard()
        self._sequence = sequence
        self.setText(sequence)
        self.sequence_changed.emit(sequence)

    def _cancel_recording(self) -> None:
        if not self._recording:
            return
        self._recording = False
        self._pending_sequence = ""
        self._pending_key = 0
        self.releaseKeyboard()
        self.setText(self._sequence)
        self.recording_canceled.emit()

    def keyPressEvent(self, event) -> None:
        if not self._recording:
            super().keyPressEvent(event)
            return
        if event.isAutoRepeat():
            event.accept()
            return

        key = event.key()
        if key == Qt.Key.Key_Escape:
            self._cancel_recording()
            event.accept()
            return
        if key in self._MODIFIER_KEYS:
            event.accept()
            return

        sequence = QKeySequence(event.keyCombination()).toString(
            QKeySequence.SequenceFormat.PortableText
        )
        if sequence:
            self._pending_sequence = sequence
            self._pending_key = key
            self.setText("Release to assign")
        event.accept()

    def keyReleaseEvent(self, event) -> None:
        if not self._recording:
            super().keyReleaseEvent(event)
            return
        if (
            self._pending_sequence
            and event.key() == self._pending_key
        ):
            self._finish_recording()
        event.accept()

    def focusOutEvent(self, event) -> None:
        if self._recording:
            self._cancel_recording()
        super().focusOutEvent(event)


class _PrivateServerManagerDialog(QDialog):
    loaded = Signal(int, object)
    progress = Signal(int, object)
    link_ready = Signal(int, str, object)
    apply_server = Signal(str, str)

    def __init__(self, manager, selected, parent):
        super().__init__(parent)
        self.manager = manager
        self._cancel = None
        self._link_cancel = None
        self._pending_action = ''
        self._generation = 0
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle('Private Server Manager')
        self.setWindowIcon(parent.windowIcon())
        self.resize(680, 420)
        self.setMinimumSize(520, 320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        row = QHBoxLayout()
        row.addWidget(QLabel('Account'))
        self.account = QComboBox()
        self.account.addItems(list(manager.accounts))
        if selected:
            self.account.setCurrentText(selected)
        row.addWidget(self.account, 1)
        row.addWidget(QLabel('Place ID'))
        self.place = QLineEdit()
        self.place.setPlaceholderText('Optional')
        row.addWidget(self.place, 1)
        self.refresh = QPushButton('Refresh')
        self.refresh.clicked.connect(self._load)
        row.addWidget(self.refresh)
        layout.addLayout(row)
        self.list = QTreeWidget()
        self.list.setHeaderLabels(['Game', 'Server Name', 'Status'])
        self.list.setRootIsDecorated(False)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.list.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.list.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.list.itemSelectionChanged.connect(self._selection_changed)
        layout.addWidget(self.list, 1)
        self.status = QLabel('')
        theme_runtime.bind_style(self.status, f'color: {theme_styles.MUTED}; background: transparent;')
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.copy = QPushButton('Copy Link')
        self.copy.clicked.connect(self._copy)
        self.apply = QPushButton('Apply to Field')
        self.apply.clicked.connect(self._apply)
        buttons.addWidget(self.copy)
        buttons.addWidget(self.apply)
        buttons.addStretch(1)
        close = QPushButton('Close')
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self.loaded.connect(self._on_loaded)
        self.progress.connect(self._on_progress)
        self.link_ready.connect(self._on_link_ready)
        self.account.currentIndexChanged.connect(self._load)
        self.place.returnPressed.connect(self._load)
        self.place.textChanged.connect(self._invalidate)
        self._selection_changed()
        QTimer.singleShot(0, self._load)

    def _invalidate(self):
        self._generation += 1
        if self._cancel:
            self._cancel.set()
        if self._link_cancel:
            self._link_cancel.set()
            self._link_cancel = None
        self._pending_action = ''
        self.list.clear()
        self._row_ids = set()
        self.refresh.setEnabled(True)
        self.status.setText('Press Refresh to load servers.')
        self._selection_changed()

    def _load(self):
        self._invalidate()
        username = self.account.currentText()
        if not username:
            self.status.setText('No saved accounts.')
            return
        generation = self._generation
        self.refresh.setEnabled(False)
        self.status.setText('Loading private servers...')
        self._cancel = private_servers_mod.start_load(
            self.manager, username, self.place.text().strip(),
            lambda result: self.loaded.emit(generation, result),
            lambda rows: self.progress.emit(generation, rows),
        )

    def _on_progress(self, generation, rows):
        if generation != self._generation:
            return
        self._append_rows(rows)
        self.status.setText(f'{self.list.topLevelItemCount()} private server(s). Loading...')

    def _on_loaded(self, generation, result):
        if generation != self._generation:
            return
        self.refresh.setEnabled(True)
        if not result:
            self.status.setText('Could not load private servers.')
            self.parentWidget()._show_operation_error(result)
            return
        self._append_rows(result.data)
        self.status.setText(f'{len(result.data)} private server(s).' if result.data else 'No owned private servers found.')

    def _append_rows(self, rows):
        for row in rows:
            row_id = row.get('id') or row['link']
            if row_id in self._row_ids:
                continue
            self._row_ids.add(row_id)
            item = QTreeWidgetItem([row['game'], row['name'], row['status']])
            item.setData(0, Qt.ItemDataRole.UserRole, row['link'])
            item.setData(0, int(Qt.ItemDataRole.UserRole) + 1, dict(row))
            if not row['link']:
                item.setToolTip(0, 'Roblox did not provide a join link for this server.')
            self.list.addTopLevelItem(item)
        if not self.list.currentItem() and self.list.topLevelItemCount():
            self.list.setCurrentItem(self.list.topLevelItem(0))
        self._selection_changed()

    def _selected_link(self):
        item = self.list.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else ''

    def _selected_row(self):
        item = self.list.currentItem()
        return item.data(0, int(Qt.ItemDataRole.UserRole) + 1) if item else None

    def _selection_changed(self):
        enabled = self.list.currentItem() is not None and not self._pending_action
        self.copy.setEnabled(enabled)
        self.apply.setEnabled(enabled)
        reason = ''
        if enabled and not self._selected_link():
            reason = 'This server needs a new join link.'
        self.copy.setToolTip(reason)
        self.apply.setToolTip(reason)

    def _copy(self):
        self._use_link('copy')

    def _apply(self):
        self._use_link('apply')

    def _use_link(self, action):
        link = self._selected_link()
        row = self._selected_row() or {}
        if link:
            self._finish_action(action, str(row.get('place_id', '')), link)
            return
        if not row or self._pending_action:
            return
        reply = QMessageBox.question(
            self,
            'Generate Private Server Link',
            'This server has no join link. Generate a new join code?\n\n'
            'This replaces the server\'s current join code on Roblox.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._pending_action = action
        self._selection_changed()
        self.status.setText('Generating private server link...')
        generation = self._generation
        server_id = str(row.get('id', ''))
        self._link_cancel = private_servers_mod.start_generate_link(
            self.manager,
            self.account.currentText(),
            server_id,
            str(row.get('place_id', '')),
            lambda result: self.link_ready.emit(generation, server_id, result),
        )

    def _on_link_ready(self, generation, server_id, result):
        if generation != self._generation:
            return
        action = self._pending_action
        self._pending_action = ''
        self._link_cancel = None
        if not result:
            self.status.setText('Could not generate private server link.')
            self._selection_changed()
            self.parentWidget()._show_operation_error(result)
            return
        link = str(result.data or '')
        place_id = ''
        for index in range(self.list.topLevelItemCount()):
            item = self.list.topLevelItem(index)
            row = item.data(0, int(Qt.ItemDataRole.UserRole) + 1) or {}
            if str(row.get('id', '')) == server_id:
                place_id = str(row.get('place_id', ''))
                row['link'] = link
                item.setData(0, Qt.ItemDataRole.UserRole, link)
                item.setData(0, int(Qt.ItemDataRole.UserRole) + 1, row)
                break
        self._selection_changed()
        self._finish_action(action, place_id, link)

    def _finish_action(self, action, place_id, link):
        if action == 'copy':
            QApplication.clipboard().setText(link)
            self.status.setText('Link copied.')
        elif action == 'apply':
            self.apply_server.emit(place_id, link)
            self.accept()

    def done(self, result):
        self._generation += 1
        if self._cancel:
            self._cancel.set()
        if self._link_cancel:
            self._link_cancel.set()
        super().done(result)


class _DetachablePageHost(QWidget):
    def __init__(self, page_index: int, page_name: str, parent=None):
        super().__init__(parent)
        self.page_index = page_index
        self.page_name = page_name
        self._page: QWidget | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._content = QWidget()
        self._content_layout = QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.setSpacing(0)
        root.addWidget(self._content, 1)

        self._placeholder = QFrame()
        theme_runtime.bind_style(self._placeholder, f'background: {theme_styles.BG}; border: 0;')
        placeholder_layout = QVBoxLayout(self._placeholder)
        placeholder_layout.setContentsMargins(24, 24, 24, 24)
        placeholder_layout.setSpacing(10)
        placeholder_layout.addStretch(1)

        message = QLabel(f"{page_name} is open in another window.")
        message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        theme_runtime.bind_style(message, f'color: {theme_styles.MUTED}; font-size: 11px;')
        placeholder_layout.addWidget(message)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.show_button = QPushButton("Show Window")
        self.show_button.setFixedHeight(26)
        theme_runtime.bind_style(self.show_button, f"""
            QPushButton {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 2px 10px; border-radius: 0; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            """)
        button_row.addWidget(self.show_button)
        self.reattach_button = QPushButton("Reattach")
        self.reattach_button.setFixedHeight(26)
        theme_runtime.bind_style(self.reattach_button, f"""
            QPushButton {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 2px 10px; border-radius: 0; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            """)
        button_row.addWidget(self.reattach_button)
        button_row.addStretch(1)
        placeholder_layout.addLayout(button_row)
        placeholder_layout.addStretch(1)
        self._content_layout.addWidget(self._placeholder)
        self._placeholder.hide()

    def set_page(self, page: QWidget) -> None:
        if self._page is page:
            return
        if self._page is not None:
            self._content_layout.removeWidget(self._page)
        self._page = page
        page.setParent(self._content)
        self._content_layout.addWidget(page)
        self._placeholder.hide()

    def take_page(self) -> QWidget | None:
        page = self._page
        if page is None:
            return None
        self._content_layout.removeWidget(page)
        page.setParent(None)
        self._page = None
        self._content_layout.addWidget(self._placeholder)
        self._placeholder.show()
        return page

    def restore_page(self, page: QWidget) -> None:
        self._content_layout.removeWidget(self._placeholder)
        self.set_page(page)


class _DetachedPageWindow(QMainWindow):
    reattach_requested = Signal(int)

    def __init__(
        self,
        page_index: int,
        page_name: str,
        page: QWidget,
        icon: QIcon,
        stylesheet: str,
        parent=None,
    ):
        super().__init__(parent)
        self.page_index = page_index
        self.page_name = page_name
        self._page = page
        self._allow_close = False
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self.setWindowTitle(f"{page_name} - Evanovar RAM")
        if not icon.isNull():
            self.setWindowIcon(icon)
        theme_runtime.bind_style(self, stylesheet)
        self.resize(640, 520)
        self.setMinimumSize(480, 360)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._page_container = QWidget()
        self._page_layout = QVBoxLayout(self._page_container)
        self._page_layout.setContentsMargins(0, 0, 0, 0)
        self._page_layout.setSpacing(0)
        page.setParent(self._page_container)
        self._page_layout.addWidget(page)
        root.addWidget(self._page_container, 1)

    def release_page(self) -> QWidget | None:
        page = self._page
        if page is None:
            return None
        self._page_layout.removeWidget(page)
        page.setParent(None)
        self._page = None
        return page

    def allow_close(self) -> None:
        self._allow_close = True

    def closeEvent(self, event) -> None:
        if self._allow_close:
            super().closeEvent(event)
            return
        event.ignore()
        self.hide()
        self.reattach_requested.emit(self.page_index)


class _ResizeHandle(QSizeGrip):
    def __init__(self, parent):
        super().__init__(parent)
        theme_runtime.bind_paint(self)
        self.setObjectName("resizeHandle")
        self.setFixedSize(20, 20)
        theme_runtime.bind_style(self, 'background: transparent; border: 0;')
        self.setMask(QRegion(QPolygon([QPoint(20, 0), QPoint(20, 20), QPoint(0, 20)])))
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Resize window")
        self.setToolTip("Drag to resize. Arrow keys resize when focused.")

    def paintEvent(self, event):
        painter = QPainter(self)
        color = theme_runtime.color('TEXT') if self.underMouse() or self.hasFocus() else theme_runtime.color('MUTED')
        painter.drawPixmap(2, 2, icons.pixmap("resize", color))
        painter.end()

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def keyPressEvent(self, event):
        steps = {
            Qt.Key.Key_Left: (-10, 0), Qt.Key.Key_Right: (10, 0),
            Qt.Key.Key_Up: (0, -10), Qt.Key.Key_Down: (0, 10),
        }
        if event.key() in steps:
            dx, dy = steps[event.key()]
            window = self.window()
            window.resize(window.width() + dx, window.height() + dy)
            event.accept()
            return
        super().keyPressEvent(event)


class AccountManagerUIQt(QMainWindow): # Main Window
    def __init__(self, manager, icon_path: str | None = None):
        super().__init__()
        self.manager = manager
        self.manager.set_pre_launch_hook(
            roblox_settings_mod.apply_saved_customizations
        )
        self._last_operation_error = ("", 0.0)
        self._chromium_download_active = False
        self._chromium_status_result = None
        self._roblox_settings_records: dict[str, dict] = {}
        self._roblox_settings_pending: dict[str, str] = {}
        self._roblox_settings_file_hash = ""
        self._roblox_settings_editor_active = False
        self._roblox_settings_loading = False
        self._roblox_settings_applying = False
        self._roblox_settings_show_load_error = False
        self._roblox_settings_config: dict[str, object] = {}
        self._roblox_settings_pending_config: dict[str, object] = {}
        self._roblox_settings_auto_applying = False
        self._roblox_settings_path_changing = False
        self._roblox_settings_startup_reload = True
        self._tray_icon: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._tray_exit_requested = False
        self._tray_restore_maximized = False
        self._tray_detached_states: dict[int, str] = {}
        self._shutdown_cleanup_done = False
        self._browser_home_stop = threading.Event()
        self._admin_restart_pending = False
        self._page_hosts: dict[int, _DetachablePageHost] = {}
        self._detached_windows: dict[int, _DetachedPageWindow] = {}
        self._page_names = {
            0: "Accounts",
            1: "Auto-Rejoin",
            2: "Anti AFK",
            3: "Multi Roblox",
            4: "Settings",
            5: "Console",
            # 6 was Donations, it now lives in Settings
            # 7 is the encryption setup panel, which is not a detachable page
            8: "Headless Manager",
        }
        self._window_grid_hotkey_registered = False
        self._window_grid_hotkey_hwnd = 0
        self._diagnostics_heartbeat = QTimer(self)
        self._diagnostics_heartbeat.setInterval(5000)
        self._diagnostics_heartbeat.timeout.connect(diagnostics.pulse_ui)
        self._diagnostics_heartbeat.start()

        for candidate in [
            os.path.join(get_data_dir(), "icon.ico"),
            icon_path,
            get_resource_path("assets", "icon.ico"),
        ]:
            if candidate and os.path.exists(candidate):
                self._icon_path = candidate
                break
        else:
            self._icon_path = None

        self._drag_pos = QPoint()
        self._game_name_timer = QTimer(self)
        self._game_name_timer.setSingleShot(True)
        self._game_name_timer.timeout.connect(self._do_fetch_game_name)

        self._console_queue = diagnostics.console_queue()

        # Thread to Qt signal bridge
        self._bridge = _Bridge()
        self._bridge.account_added.connect(self._on_add_done_main)
        self._bridge.account_creator_done.connect(self._on_account_creator_done)
        self._bridge.launch_done.connect(self._on_launch_and_refresh)
        self._bridge.avatar_ready.connect(self._on_avatar_ready)
        self._bridge.rejoin_status.connect(self._on_rejoin_status)
        self._bridge.afk_tooltip.connect(self._on_afk_tooltip_signal)
        self._bridge.mr_download_done.connect(self._update_mr_h64_status)
        self._bridge.shortcut_toggle_done.connect(self._on_shortcut_toggle_done)
        self._bridge.chromium_progress.connect(self._on_chromium_progress)
        self._bridge.chromium_done.connect(self._on_chromium_done)
        self._bridge.chromium_status.connect(self._on_chromium_status)
        self._bridge.roblox_download_progress.connect(self._on_roblox_download_progress)
        self._bridge.roblox_download_done.connect(self._on_roblox_download_done)
        self._bridge.presence_update.connect(self._on_presence_update)
        self._bridge.plus_status_done.connect(self._on_plus_status_done)
        self._bridge.cookie_validated.connect(self._on_cookie_validated)
        self._bridge.cookie_check_done.connect(self._on_cookie_check_done)
        self._bridge.console_wakeup.connect(self._drain_console_queue)
        diagnostics.set_console_wakeup(self._bridge.console_wakeup.emit)
        self._bridge.update_available.connect(self._on_update_available)
        self._bridge.update_check_finished.connect(self._on_update_check_finished)
        self._bridge.join_place_resolved.connect(self._on_join_place_resolved)
        self._bridge.recent_game_saved.connect(self._refresh_recent_games)
        self._bridge.headless_update.connect(self._on_headless_update)
        self._bridge.headless_avatar_ready.connect(self._on_headless_avatar_ready)
        self._bridge.roblox_settings_loaded.connect(self._on_roblox_settings_loaded)
        self._bridge.roblox_settings_applied.connect(self._on_roblox_settings_applied)
        self._bridge.roblox_settings_auto_applied.connect(
            self._on_roblox_settings_auto_applied
        )
        self._bridge.roblox_settings_path_changed.connect(
            self._on_roblox_settings_path_changed
        )

        # Account Activity Monitor
        self._presence_mod = presence_mod
        self._presence_scanner = None
        self._presence_dots: dict[str, QLabel] = {}
        self._online_usernames: set[str] = set()
        self._activity_snapshot: dict[str, dict] = {}
        self._activity_widgets: dict[str, QWidget] = {}
        self._activity_labels: dict[str, tuple[QLabel, QLabel]] = {}

        # Roblox Window Renamer
        self._window_renamer: window_renamer_mod.RobloxWindowRenamer | None = None

        # Cookie Validator
        self._cv_mod = cookie_validator_mod
        self._animations_on = motion.animations_enabled(actions.load_ui_settings())
        self._cv_validator = None
        # last check per account, not saved
        self._cookie_checks: dict[str, tuple[str, float]] = {}
        self._invalid_badges: dict[str, QLabel] = {}
        self._account_avatar_containers: dict[str, QWidget] = {}
        self._account_name_labels: dict[str, QLabel] = {}
        self._plus_badges: dict[str, QLabel] = {}
        self._account_rows: dict[str, QWidget] = {}

        self._avatar_labels: dict[str, QLabel] = {}
        self._current_group: str | None = None
        self._group_bar_lay: QHBoxLayout | None = None

        self._ar_configs: dict = ar.load_configs() # {username: config_dict}
        self._ar_workers: dict[str, ar.AutoRejoinWorker] = {} # {username: worker}
        self._ar_statuses: dict[str, str] = {}
        self._ar_list: QListWidget | None = None
        self._headless_manager: headless_manager_mod.HeadlessManager | None = None
        self._headless_latest_rows: list[dict] = []
        self._headless_avatar_labels: dict[str, QLabel] = {}

        # WebSocket server
        self._ws_server: ws_mod.WebSocketServer | None = ws_mod.WebSocketServer(
            manager=self.manager,
            ar_workers=self._ar_workers,
            ar_configs=self._ar_configs,
            get_settings=actions.load_ui_settings,
            rejoin_status_callback=self._bridge.rejoin_status.emit,
            refresh_ui_callback=lambda: self._bridge.account_added.emit(
                OperationResult.success()
            ),
        )

        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        self.setWindowTitle("Evanovar's Roblox Account Manager")
        self._init_window_size()
        if self._icon_path:
            try:
                self.setWindowIcon(QIcon(self._icon_path))
            except Exception:
                pass

        self._apply_stylesheet()
        self._build_ui()
        splash.status("Finishing setup", 0.9)
        self._setup_system_tray()

        _data_folder = get_data_dir()
        _enc_cfg = EncryptionConfig(os.path.join(_data_folder, "encryption_config.json"))
        self._setup_needed = not _enc_cfg.is_setup_complete()
        if self._setup_needed:
            for b in self._normal_nav_btns:
                b.hide()
            self._setup_nav_btn.show()
            self._setup_nav_btn.setChecked(True)
            self._page_stack.setCurrentWidget(self._setup_panel)

        self._bridge.game_name_ready.connect(self._game_name_label.setText)

        self._refresh_account_list()
        self._refresh_recent_games()
        self._update_encryption_badge()
        # Apply persisted settings that affect widgets built in _build_ui
        S = actions.load_ui_settings()
        self._place_id_edit.setCurrentText(S.get("last_place_id", ""))
        self._private_server_edit.setCurrentText(S.get("last_private_server", ""))

        if S.get("last_place_id"):
            self._schedule_game_name_fetch()

        if S.get("enable_multi_select", False):
            self._account_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

        if S.get("enable_topmost", False):
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            self.show()

        if S.get("optimize_roblox_ram", False):
            self._start_ram_boost()

        if S.get("rename_roblox_windows", False):
            self._start_rename_windows()

        if S.get("presence_indicator", False):
            self._start_presence_scanner()

        if S.get("roblox_installer_fix", False):
            try:
                RobloxAPI.quarantine_installers()
            except Exception as e:
                print(f"[ERROR] Failed to quarantine installers: {e}")

        app_login_mod.restore_leftovers()

        if S.get("websocket_enabled") and S.get("developer_mode"):
            self._ws_server.start()

        if S.get("headless_manager_enabled", False):
            self._start_headless_manager()

        if S.get("window_grid_enabled", False):
            QTimer.singleShot(
                0,
                lambda: self._apply_window_grid_hotkey(show_error=False),
            )

        if roblox_settings_mod.has_startup_customizations():
            QTimer.singleShot(0, self._start_roblox_auto_apply)

        QTimer.singleShot(2500, self._start_cookie_validator)
        QTimer.singleShot(500, self._start_update_check)
        if S.get("browser_type", "chrome") == "chromium":
            QTimer.singleShot(1500, self._start_chromium_status_check)
        self._theme_manager = theme_runtime.get_manager()
        self._theme_manager.register(self)
        self._theme_manager.failed.connect(self._on_theme_failed)
        print("[INFO] UI ready")


    def _on_theme_failed(self, detail):
        self._show_operation_error(OperationResult.failure(
            'BACKGROUND_DECODE_FAILED', 'Background Could Not Open',
            'Choose another background file. Your theme colors are still available.',
            detail=detail,
        ))

    def _apply_stylesheet(self):
        theme_runtime.bind_style(self, theme_styles.MAIN + theme_styles.COMMON)

    def _build_ui(self): # build the main window UI structure
        central = QWidget(self)
        self.setCentralWidget(central)

        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_title_bar())

        self._page_stack = QStackedWidget()
        self._built_pages = {0, 1, 2, 3, 7}
        self._lazy_page_builders = {
            4: self._build_settings_panel,
            5: self._build_console_panel,
            8: self._build_headless_panel,
        }

        for index, page_name in self._page_names.items():
            host = _DetachablePageHost(index, page_name)
            host.show_button.clicked.connect(
                lambda _=False, idx=index: self._show_detached_page(idx)
            )
            host.reattach_button.clicked.connect(
                lambda _=False, idx=index: self._reattach_page(idx)
            )
            self._page_hosts[index] = host
            self._page_stack.addWidget(host)

        _accounts_page = QWidget()
        _acc_lay = QHBoxLayout(_accounts_page)
        _acc_lay.setContentsMargins(0, 0, 0, 0)
        _acc_lay.setSpacing(0)
        _acc_lay.addWidget(self._build_center_panel(), 1)
        _acc_lay.addWidget(self._build_right_panel())

        self._page_hosts[0].set_page(_accounts_page)
        self._page_hosts[1].set_page(self._build_auto_rejoin_panel())
        self._page_hosts[2].set_page(self._build_anti_afk_panel())
        self._page_hosts[3].set_page(self._build_multi_roblox_panel())
        self._setup_panel = self._build_setup_panel()
        self._page_stack.addWidget(self._setup_panel)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_nav_panel())
        body.addWidget(self._page_stack, 1)
        outer.addLayout(body, 1)

        self._resize_handle = _ResizeHandle(central)
        self._position_resize_handle()

    def _show_page(self, index: int) -> None:
        self._ensure_page_built(index)
        if index == 8 and hasattr(self, "_headless_list"):
            self._refresh_headless_list(self._headless_latest_rows)
        host = self._page_hosts[index]
        changed = self._page_stack.currentWidget() is not host
        self._page_stack.setCurrentWidget(host)
        if changed:
            motion.fade_in(self._page_stack.currentWidget(), enabled=self._animations_on)
        if index in self._detached_windows:
            self._show_detached_page(index)

    def _ensure_page_built(self, index: int) -> None:
        if index not in self._built_pages:
            builder = self._lazy_page_builders.get(index)
            if builder is not None:
                page = builder()
                self._page_hosts[index].set_page(page)
                self._built_pages.add(index)
                if index == 4:
                    self._start_chromium_status_check()
                    self._load_roblox_settings(show_error=False)
                elif index == 5:
                    self._drain_console_queue()
                elif index == 8:
                    self._refresh_headless_list(self._headless_latest_rows)

    def _show_page_context_menu(self, index: int, global_pos: QPoint) -> None:
        menu = QMenu(self)
        if index in self._detached_windows:
            show_action = menu.addAction("Show Window")
            reattach_action = menu.addAction("Reattach to Main Window")
            selected = menu.exec(global_pos)
            if selected == show_action:
                self._show_detached_page(index)
            elif selected == reattach_action:
                self._reattach_page(index)
            return

        open_action = menu.addAction("Open in New Window")
        menu.addSeparator()
        label = next((n for n, i in self._NAV_PAGES.items() if i == index), None)
        hide_action = menu.addAction(f"Hide {label}") if label else None
        if hide_action is not None:
            hide_action.setEnabled(len(self._nav_order) - len(self._nav_hidden) > 1)
        show_actions = self._add_show_category_menu(menu)
        default_action = self._add_nav_default_action(menu)
        chosen = menu.exec(global_pos)
        if chosen == open_action:
            self._detach_page(index)
        elif hide_action is not None and chosen == hide_action:
            self._set_nav_layout(self._nav_order, self._nav_hidden | {label})
        elif chosen in show_actions:
            self._set_nav_layout(self._nav_order, self._nav_hidden - show_actions[chosen])
        elif chosen == default_action:
            self._set_nav_layout(category_layout.DEFAULT_ORDER, set())

    def _exec_nav_menu(self, menu: QMenu, global_pos: QPoint):
        return menu.exec(global_pos)

    def _nav_is_default(self) -> bool:
        return list(self._nav_order) == list(category_layout.DEFAULT_ORDER) and not self._nav_hidden

    def _add_nav_default_action(self, menu: QMenu):
        menu.addSeparator()
        action = menu.addAction("Set to Default")
        action.setToolTip("Restore the original category order and show every category")
        action.setEnabled(not self._nav_is_default())
        return action

    def _add_show_category_menu(self, menu: QMenu) -> dict:
        hidden = [n for n in self._nav_order if n in self._nav_hidden]
        if not hidden:
            return {}
        show_menu = menu.addMenu("Show Category")
        show_actions = {show_menu.addAction(name): {name} for name in hidden}
        if len(hidden) > 1:
            show_menu.addSeparator()
            show_actions[show_menu.addAction("Show All")] = set(hidden)
        return show_actions

    def _show_nav_panel_menu(self, global_pos: QPoint) -> None:
        if getattr(self, "_setup_needed", False):
            return
        menu = QMenu(self)
        show_actions = self._add_show_category_menu(menu)
        default_action = self._add_nav_default_action(menu)
        chosen = self._exec_nav_menu(menu, global_pos)
        if chosen in show_actions:
            self._set_nav_layout(self._nav_order, self._nav_hidden - show_actions[chosen])
        elif chosen == default_action:
            self._set_nav_layout(category_layout.DEFAULT_ORDER, set())

    def _visible_nav_buttons(self) -> list[QPushButton]:
        return [
            self._nav_btns_by_label[n] for n in self._nav_order
            if n not in self._nav_hidden and self._nav_btns_by_label[n].isVisible()
        ]

    def _on_nav_reorder(self, label: str, before) -> None:
        visible = [n for n in self._nav_order if n not in self._nav_hidden]
        new_order = account_order.move_account(self._nav_order, label, before, visible)
        if new_order != self._nav_order:
            self._set_nav_layout(new_order, self._nav_hidden)

    def _set_nav_layout(self, order, hidden) -> None:
        values = category_layout.to_settings(order, hidden)
        for key, value in values.items():
            actions.save_ui_setting(key, value)
        self._nav_order, self._nav_hidden = category_layout.load(values)
        self._apply_nav_layout()
        print("[INFO] Category layout saved.")

    def _apply_nav_layout(self) -> None:
        lay = self._nav_btn_lay
        for btn in self._normal_nav_btns:
            lay.removeWidget(btn)
        for name in self._nav_order:
            lay.addWidget(self._nav_btns_by_label[name])
        if getattr(self, "_setup_needed", False):
            return  # every category stays hidden until encryption setup is done
        for name, btn in self._nav_btns_by_label.items():
            btn.setVisible(name not in self._nav_hidden)
        current = next((b for b in self._normal_nav_btns if b.isChecked()), None)
        if current is not None and current.text() in self._nav_hidden:
            first = next(n for n in self._nav_order if n not in self._nav_hidden)
            self._nav_btns_by_label[first].setChecked(True)
            if hasattr(self, "_page_hosts"):
                self._show_page(self._NAV_PAGES[first])

    def _detach_page(self, index: int) -> None:
        if index not in self._page_hosts:
            return
        if index in self._detached_windows:
            self._show_detached_page(index)
            return

        self._ensure_page_built(index)
        host = self._page_hosts[index]
        page = host.take_page()
        if page is None:
            return

        detached = _DetachedPageWindow(
            index,
            self._page_names[index],
            page,
            self.windowIcon(),
            theme_runtime.get_manager().style_template(self),
        )
        detached.reattach_requested.connect(self._reattach_page)
        if self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint:
            detached.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        detached.resize(max(640, self.width()), max(520, self.height()))
        self._detached_windows[index] = detached
        detached.show()
        detached.raise_()
        detached.activateWindow()
        print(f"[INFO] Opened {self._page_names[index]} in a separate window")

    def _show_detached_page(self, index: int) -> None:
        detached = self._detached_windows.get(index)
        if detached is None:
            return
        if detached.isMinimized():
            detached.showNormal()
        else:
            detached.show()
        detached.raise_()
        detached.activateWindow()

    def _reattach_page(self, index: int) -> None:
        detached = self._detached_windows.pop(index, None)
        host = self._page_hosts.get(index)
        if detached is None or host is None:
            return

        page = detached.release_page()
        if page is not None:
            host.restore_page(page)
        detached.allow_close()
        detached.hide()
        QTimer.singleShot(0, detached.close)
        self._tray_detached_states.pop(index, None)
        print(f"[INFO] Reattached {self._page_names[index]} to the main window")

    def _hide_detached_pages_for_tray(self) -> None:
        self._tray_detached_states = {}
        for index, detached in self._detached_windows.items():
            if not detached.isVisible():
                continue
            if detached.isMaximized():
                state = "maximized"
            elif detached.isMinimized():
                state = "minimized"
            else:
                state = "normal"
            self._tray_detached_states[index] = state
            detached.hide()

    def _restore_detached_pages_from_tray(self) -> None:
        states = dict(self._tray_detached_states)
        self._tray_detached_states.clear()
        for index, state in states.items():
            detached = self._detached_windows.get(index)
            if detached is None:
                continue
            if state == "maximized":
                detached.showMaximized()
            elif state == "minimized":
                detached.showMinimized()
            else:
                detached.showNormal()

    def _close_detached_pages(self) -> None:
        detached_windows = list(self._detached_windows.values())
        self._detached_windows.clear()
        self._tray_detached_states.clear()
        for detached in detached_windows:
            detached.allow_close()
            detached.close()

    # Title bar
    def _build_title_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("titleBar")
        bar.setFixedHeight(32)

        lay = QHBoxLayout(bar)
        lay.setContentsMargins(10, 0, 0, 0)
        lay.setSpacing(0)

        if self._icon_path:
            pix = QPixmap(self._icon_path)
            if not pix.isNull():
                pm = pix.scaled(16, 16,
                                Qt.AspectRatioMode.KeepAspectRatio,
                                Qt.TransformationMode.SmoothTransformation)
                ico_lbl = QLabel()
                ico_lbl.setPixmap(pm)
                ico_lbl.setContentsMargins(0, 6, 8, 6)
                lay.addWidget(ico_lbl)

        title = QLabel("Evanovar's Roblox Account Manager")
        title.setObjectName("titleText")
        lay.addWidget(title)
        lay.addStretch(1)

        min_btn = QPushButton("-")
        min_btn.setObjectName("titleButton")
        min_btn.clicked.connect(self.showMinimized)
        lay.addWidget(min_btn)

        close_btn = QPushButton("x")
        close_btn.setObjectName("closeButton")
        close_btn.clicked.connect(self.close)
        lay.addWidget(close_btn)

        return bar

    def _init_window_size(self) -> None:
        self._window_size_save_timer = QTimer(self)
        self._window_size_save_timer.setSingleShot(True)
        self._window_size_save_timer.setInterval(400)
        self._window_size_save_timer.timeout.connect(self._save_window_size)
        self.setMinimumSize(640, 520)

        size = self.minimumSize()
        saved = actions.load_ui_settings().get("main_window_size")
        if (isinstance(saved, list) and len(saved) == 2
                and all(type(value) is int and value > 0 for value in saved)):
            screen = self.screen()
            available = screen.availableGeometry().size() if screen else QSize(640, 520)
            size = QSize(min(saved[0], available.width()), min(saved[1], available.height()))
            size = size.expandedTo(self.minimumSize())
        self.resize(size)
        self._last_saved_window_size = [self.width(), self.height()]

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_resize_handle()
        if (hasattr(self, "_window_size_save_timer") and self.isVisible()
                and not self.isMaximized() and not self.isFullScreen()
                and not self.isMinimized()):
            self._window_size_save_timer.start()

    def _position_resize_handle(self) -> None:
        handle = getattr(self, "_resize_handle", None)
        if handle is not None:
            parent = handle.parentWidget()
            handle.move(parent.width() - handle.width(), parent.height() - handle.height())
            handle.raise_()

    def _save_window_size(self) -> None:
        self._window_size_save_timer.stop()
        geometry_size = self.size()
        if self.isMaximized() or self.isFullScreen() or self.isMinimized():
            geometry_size = self.normalGeometry().size()
        if not geometry_size.isValid():
            return
        size = [geometry_size.width(), geometry_size.height()]
        if size == self._last_saved_window_size:
            return
        try:
            actions.save_ui_setting("main_window_size", size)
        except Exception as exc:
            print(f"[WARNING] Could not save window size: {exc}")
        else:
            self._last_saved_window_size = size

    # Drag window
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() <= 32:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and not self._drag_pos.isNull():
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_pos = QPoint()
        super().mouseReleaseEvent(event)

    # Left nav panel
    _NAV_PAGES = {
        "Accounts": 0,
        "Auto-Rejoin": 1,
        "Anti AFK": 2,
        "Multi Roblox": 3,
        "Headless Manager": 8,
        "Settings": 4,
        "Console": 5,
    }
    _NAV_ICONS = {
        "Accounts": "accounts", "Auto-Rejoin": "refresh", "Anti AFK": "clock",
        "Multi Roblox": "windows", "Headless Manager": "eye-off",
        "Settings": "sliders", "Console": "terminal",
    }

    def _build_nav_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("navPanel")
        panel.setFixedWidth(122)
        panel.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        panel.customContextMenuRequested.connect(
            lambda pos: self._show_nav_panel_menu(panel.mapToGlobal(pos))
        )

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(8, 12, 8, 12)
        lay.setSpacing(10)

        # category buttons live in their own layout so they can be reordered
        self._nav_btn_lay = QVBoxLayout()
        self._nav_btn_lay.setContentsMargins(0, 0, 0, 0)
        self._nav_btn_lay.setSpacing(10)
        lay.addLayout(self._nav_btn_lay)

        self._normal_nav_btns: list[QPushButton] = []
        self._nav_btns_by_label: dict[str, QPushButton] = {}
        self._nav_drag = _NavDragFilter(panel, self._visible_nav_buttons, parent=self)
        self._nav_drag.reorder_requested.connect(self._on_nav_reorder)

        for label in category_layout.DEFAULT_ORDER:
            btn = QPushButton(label)
            btn.setObjectName("navTab")
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setChecked(label == "Accounts")
            theme_runtime.bind_icon(btn, self._NAV_ICONS[label])
            page_idx = self._NAV_PAGES[label]
            btn.clicked.connect(lambda _=False, idx=page_idx: self._show_page(idx))
            btn.setToolTip("Hold and drag to reorder, right-click for options")
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, button=btn, idx=page_idx:
                self._show_page_context_menu(idx, button.mapToGlobal(pos))
            )
            self._nav_btn_lay.addWidget(btn)
            self._normal_nav_btns.append(btn)
            self._nav_btns_by_label[label] = btn
            btn.installEventFilter(self._nav_drag)

        # widen the panel so the longest label fits even when bold (checked)
        nav_font = QFont("Segoe UI")
        nav_font.setPixelSize(12)
        nav_font.setBold(True)
        metrics = QFontMetrics(nav_font)
        widest = max(metrics.horizontalAdvance(b.text()) for b in self._normal_nav_btns)
        panel.setFixedWidth(max(122, widest + icons.ICON_SIZE + 8 + 18 + 16 + 6))

        self._nav_order, self._nav_hidden = category_layout.load(actions.load_ui_settings())
        self._apply_nav_layout()

        # Setup nav button
        self._setup_nav_btn = QPushButton("Setup")
        self._setup_nav_btn.setObjectName("navTab")
        theme_runtime.bind_icon(self._setup_nav_btn, "shield")
        self._setup_nav_btn.setCheckable(True)
        self._setup_nav_btn.setAutoExclusive(True)
        self._setup_nav_btn.setChecked(False)
        self._setup_nav_btn.clicked.connect(
            lambda: self._page_stack.setCurrentWidget(self._setup_panel)
        )
        self._setup_nav_btn.hide() # shown when setup needed (hidden by default)
        lay.addWidget(self._setup_nav_btn)

        lay.addStretch(1)

        kill_roblox_button = QPushButton("Kill All Roblox")
        kill_roblox_button.setToolTip("Close every running Roblox process")
        theme_runtime.bind_icon(kill_roblox_button, "power")
        kill_roblox_button.clicked.connect(self._on_kill_all_roblox)
        lay.addWidget(kill_roblox_button)

        ver_lbl = QLabel(f"Version : {APP_VERSION}")
        ver_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft)
        theme_runtime.bind_style(ver_lbl, f'color: {theme_styles.MUTED}; font-size: 9px; background: transparent;')
        lay.addWidget(ver_lbl)
        return panel

    def _build_setup_panel(self) -> QWidget: # Encryption setup panel
        panel = QWidget()
        panel.setObjectName("centerPanel")
        root = QVBoxLayout(panel)
        root.setContentsMargins(28, 22, 28, 20)
        root.setSpacing(14)

        hdr = QLabel("Choose your encryption method")
        theme_runtime.bind_style(hdr, 'font-size: 14px; font-weight: 700;')
        sub = QLabel(
            "Your account cookies will be stored locally. "
            "Choose how they are protected."
        )
        theme_runtime.bind_style(sub, f'color: {theme_styles.MUTED}; font-size: 11px;')
        sub.setWordWrap(True)
        root.addWidget(hdr)
        root.addWidget(sub)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        theme_runtime.bind_style(sep, f'color: {theme_styles.LINE};')
        root.addWidget(sep)

        self._setup_stack = QStackedWidget()
        root.addWidget(self._setup_stack, 1)

        choice_w = QWidget()
        choice_lay = QVBoxLayout(choice_w)
        choice_lay.setContentsMargins(0, 0, 0, 0)
        choice_lay.setSpacing(10)

        _btn_style = (
            f'QPushButton {{ background: {theme_styles.INPUT}; color: {theme_styles.TEXT};  border: 1px solid {theme_styles.LINE}; border-radius: 0;  padding: 10px 16px; font-size: 12px; text-align: left; }}QPushButton:hover {{ background: {theme_styles.SELECT}; border-color: {theme_styles.HOVER}; }}QPushButton:checked {{ background: {theme_styles.ACCENT_DEEP}; border-color: {theme_styles.FG_ACCENT}; color: {theme_styles.TEXT}; }}'
        )

        btn_group = QButtonGroup(self)
        btn_group.setExclusive(True)

        self._setup_hw_btn = QPushButton(
            "Hardware Encryption\n"
            "   Tied to this PC. No password needed. Not portable."
        )
        self._setup_hw_btn.setCheckable(True)
        theme_runtime.bind_style(self._setup_hw_btn, _btn_style)

        self._setup_pw_btn = QPushButton(
            "Password Encryption\n"
            "   Portable across PCs. No recovery if password is lost."
        )
        self._setup_pw_btn.setCheckable(True)
        self._setup_pw_btn.setChecked(True)
        theme_runtime.bind_style(self._setup_pw_btn, _btn_style)

        self._setup_none_btn = QPushButton(
            "No Encryption\n"
            "   Cookies stored in plain text. Not secure."
        )
        self._setup_none_btn.setCheckable(True)
        theme_runtime.bind_style(self._setup_none_btn, _btn_style)

        for b in (self._setup_hw_btn, self._setup_pw_btn, self._setup_none_btn):
            btn_group.addButton(b)
            choice_lay.addWidget(b)

        choice_lay.addStretch()

        cont_row = QHBoxLayout()
        choose_folder_btn = QPushButton("Choose Data Folder")
        choose_folder_btn.clicked.connect(self._on_choose_data_folder)
        cont_row.addWidget(choose_folder_btn)
        cont_row.addStretch()
        self._setup_continue_btn = QPushButton("Continue")
        theme_runtime.bind_style(self._setup_continue_btn, f"""
            QPushButton {{ background: {theme_styles.SELECT}; border: 1px solid {theme_styles.LINE}; min-height: 30px; min-width: 120px; font-weight: 700; text-align: center; color: {theme_styles.TEXT}; border-radius: 0; }}
            QPushButton:hover {{ background: {theme_styles.HOVER}; }}
            QPushButton:pressed {{ background: {theme_styles.PRESSED}; }}
            """)
        cont_row.addWidget(self._setup_continue_btn)
        choice_lay.addLayout(cont_row)

        self._setup_stack.addWidget(choice_w) # idx 0

        pw_w = QWidget()
        pw_lay = QVBoxLayout(pw_w)
        pw_lay.setContentsMargins(0, 0, 0, 0)
        pw_lay.setSpacing(10)

        warn = QLabel(
            "IMPORTANT: There is NO password recovery.\n"
            "A lost password means permanent data loss."
        )
        theme_runtime.bind_style(warn, f'color: {theme_styles.NOTE}; font-size: 11px;')
        pw_lay.addWidget(warn)

        pw_lay.addWidget(QLabel("Enter your password (min. 8 characters):"))
        self._setup_pw_entry1 = QLineEdit()
        self._setup_pw_entry1.setEchoMode(QLineEdit.EchoMode.Password)
        self._setup_pw_entry1.setPlaceholderText("Password")
        pw_lay.addWidget(self._setup_pw_entry1)

        pw_lay.addWidget(QLabel("Confirm password:"))
        self._setup_pw_entry2 = QLineEdit()
        self._setup_pw_entry2.setEchoMode(QLineEdit.EchoMode.Password)
        self._setup_pw_entry2.setPlaceholderText("Confirm password")
        pw_lay.addWidget(self._setup_pw_entry2)

        self._setup_pw_err = QLabel("")
        theme_runtime.bind_style(self._setup_pw_err, 'color: @RAM_ERROR@; font-size: 11px;')
        pw_lay.addWidget(self._setup_pw_err)

        pw_lay.addStretch()

        pw_btn_row = QHBoxLayout()
        pw_btn_row.setSpacing(8)
        pw_back = QPushButton("Back")
        self._setup_pw_confirm_btn = QPushButton("Confirm")
        theme_runtime.bind_style(self._setup_pw_confirm_btn, f"""
            QPushButton {{ background: {theme_styles.SELECT}; border: 1px solid {theme_styles.LINE}; min-height: 30px; min-width: 120px; font-weight: 700; text-align: center; color: {theme_styles.TEXT}; border-radius: 0; }}
            QPushButton:hover {{ background: {theme_styles.HOVER}; }}
            QPushButton:pressed {{ background: {theme_styles.PRESSED}; }}
            """)
        pw_btn_row.addWidget(pw_back)
        pw_btn_row.addStretch()
        pw_btn_row.addWidget(self._setup_pw_confirm_btn)
        pw_lay.addLayout(pw_btn_row)

        self._setup_stack.addWidget(pw_w)       # idx 1

        def _on_continue():
            if self._setup_hw_btn.isChecked():
                _do_hardware()
            elif self._setup_none_btn.isChecked():
                _do_none()
            else:
                self._setup_pw_entry1.clear()
                self._setup_pw_entry2.clear()
                self._setup_pw_err.setText("")
                self._setup_stack.setCurrentIndex(1)

        def _do_hardware():
            try:
                self.manager.switch_encryption_method("hardware")
            except Exception as exc:
                _show_error(self, "Could Not Enable Hardware Encryption", str(exc))
                return
            _show_info(self, "Hardware Encryption Enabled",
                       "Hardware-based encryption is now active.\n"
                       "Your accounts will be encrypted automatically.")
            self._on_setup_complete()

        def _do_none():
            res = QMessageBox.warning(
                self, "No Encryption",
                "Your account data will be stored in plain text.\n"
                "Anyone with access to your files can read your cookies.\n\n"
                "Are you sure you want to continue without encryption?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if res == QMessageBox.StandardButton.Yes:
                self.manager.encryption_config.disable_encryption()
                self._on_setup_complete()

        def _on_confirm_pw():
            pw1 = self._setup_pw_entry1.text()
            pw2 = self._setup_pw_entry2.text()
            if len(pw1) < 8:
                self._setup_pw_err.setText("Password must be at least 8 characters.")
                return
            if pw1 != pw2:
                self._setup_pw_err.setText("Passwords do not match.")
                return
            try:
                self.manager.switch_encryption_method("password", password=pw1)
            except Exception as exc:
                _show_error(self, "Could Not Enable Password Encryption", str(exc))
                return
            self._setup_pw_entry1.clear()
            self._setup_pw_entry2.clear()
            _show_info(self, "Password Encryption Enabled",
                       "Password encryption is now active.\n"
                       "Keep your password safe, there is no recovery method.")
            self._on_setup_complete()

        self._setup_continue_btn.clicked.connect(_on_continue)
        pw_back.clicked.connect(lambda: self._setup_stack.setCurrentIndex(0))
        self._setup_pw_confirm_btn.clicked.connect(_on_confirm_pw)

        return panel

    def _on_setup_complete(self):
        self._update_encryption_badge()
        self._setup_nav_btn.hide()
        self._setup_needed = False
        if hasattr(self, "_nav_btns_by_label"):
            self._apply_nav_layout()
            first = next(n for n in self._nav_order if n not in self._nav_hidden)
            self._nav_btns_by_label[first].setChecked(True)
            self._show_page(self._NAV_PAGES[first])
        else:
            for b in self._normal_nav_btns:
                b.show()
            self._normal_nav_btns[0].setChecked(True) # Accounts
            self._page_stack.setCurrentIndex(0)

    @staticmethod
    def _make_split_button(label: str, icon_name: str, *, primary: bool = False) -> QToolButton:
        button = QToolButton()
        button.setText(label)
        theme_runtime.bind_icon(button, icon_name)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        button.setMenu(QMenu(button))

        background = theme_styles.SELECT if primary else theme_styles.INPUT
        hover = theme_styles.HOVER if primary else theme_styles.SELECT
        pressed = theme_styles.PRESSED if primary else theme_styles.SELECT
        weight = 700 if primary else 400
        theme_runtime.bind_style(button, f"""
            QToolButton {{
                background: {background}; border: 1px solid {theme_styles.LINE};
                min-height: 28px; font-size: 12px; font-weight: {weight}; padding: 3px 28px 3px 8px;
                text-align: center; color: {theme_styles.TEXT};
            }}
            QToolButton:hover {{ background: {hover}; }}
            QToolButton:pressed {{ background: {pressed}; }}
            QToolButton::menu-button {{ width: 24px; border-left: 1px solid {theme_styles.LINE}; }}
            QToolButton::menu-arrow {{ width: 9px; height: 9px; }}
            """)
        return button

    def _build_center_panel(self) -> QFrame: # Main account list
        panel = QFrame()
        panel.setObjectName("centerPanel")

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(0)

        section_title = QLabel("Account List")
        section_title.setObjectName("sectionTitle")
        header_row.addWidget(section_title)

        header_row.addStretch(1)

        # encryption label
        self._enc_label = QLabel()
        self._enc_label.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
        header_row.addWidget(self._enc_label)

        lay.addLayout(header_row)

        # account search
        self._account_query = ""
        self._account_search = QLineEdit()
        self._account_search.setPlaceholderText("Search accounts (Ctrl+F)")
        self._account_search.setClearButtonEnabled(True)
        self._account_search.setAccessibleName("Search accounts")
        self._account_search_timer = QTimer(self)
        self._account_search_timer.setSingleShot(True)
        self._account_search_timer.setInterval(150)
        self._account_search_timer.timeout.connect(self._apply_account_search)
        self._account_search.textChanged.connect(
            lambda _text: self._account_search_timer.start()
        )
        QShortcut(
            QKeySequence(QKeySequence.StandardKey.Find), self,
            activated=self._focus_account_search,
        )
        clear_search = QShortcut(
            QKeySequence("Escape"), self._account_search,
            activated=self._account_search.clear,
        )
        clear_search.setContext(Qt.ShortcutContext.WidgetShortcut)
        lay.addWidget(self._account_search)

        # group section
        self._group_scroll = QScrollArea()
        self._group_scroll.setObjectName("groupScroll")
        self._group_scroll.setWidgetResizable(True)
        self._group_scroll.setFixedHeight(28)
        self._group_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._group_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        _group_bar_widget = QWidget()
        theme_runtime.bind_style(_group_bar_widget, 'background: transparent;')
        self._group_bar_lay = QHBoxLayout(_group_bar_widget)
        self._group_bar_lay.setContentsMargins(0, 0, 0, 0)
        self._group_bar_lay.setSpacing(4)
        self._group_scroll.setWidget(_group_bar_widget)
        lay.addWidget(self._group_scroll)

        # account list widget
        self._account_list = QListWidget()
        self._account_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._account_list.customContextMenuRequested.connect(self._on_account_context_menu)

        self._drag_filter = _DragDropFilter(
            self._account_list,
            get_avatar=lambda u: self._avatar_labels[u].pixmap() if u in self._avatar_labels else None,
            parent=self,
        )
        self._account_list.viewport().installEventFilter(self._drag_filter)
        self._drag_filter.reorder_requested.connect(self._on_account_reorder)

        lay.addWidget(self._account_list, 1)

       # Add and Remove buttons row
        bottom = QHBoxLayout()
        bottom.setSpacing(6)

        # Add account button
        self._add_btn = self._make_split_button("Add Account", "plus")

        # Dropdown menu for add button
        add_menu = self._add_btn.menu()
        act_app = add_menu.addAction("Add via Roblox App")
        act_cookie = add_menu.addAction("Import Cookie")
        act_userpass = add_menu.addAction("Import User:Pass")
        act_creator = add_menu.addAction("Account Creator")
        act_js = add_menu.addAction("Javascript")
        act_app.triggered.connect(self._on_add_account_app)
        act_cookie.triggered.connect(self._on_import_cookie)
        act_userpass.triggered.connect(self._on_import_userpass)
        act_creator.triggered.connect(self._on_account_creator)
        act_js.triggered.connect(self._on_add_javascript)
        self._add_btn.clicked.connect(self._on_add_account_browser)

        # Remove Button
        remove_btn = QPushButton("Remove")
        theme_runtime.bind_icon(remove_btn, "trash")
        remove_btn.setFixedWidth(86)
        remove_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        theme_runtime.bind_style(remove_btn, f"""
            QPushButton {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; font-size: 12px; min-height: 28px; padding: 3px 8px; text-align: center; color: {theme_styles.TEXT}; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            QPushButton:pressed {{ background: {theme_styles.SELECT}; }}
            """)
        remove_btn.clicked.connect(self._on_remove_account)

        bottom.addWidget(self._add_btn, 1)
        bottom.addWidget(remove_btn)
        bottom.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(bottom)

        return panel

    def _build_auto_rejoin_panel(self) -> QFrame: # Auto Rejoin
        panel = QFrame()
        panel.setObjectName("centerPanel")

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        ttl = QLabel("Auto-Rejoin")
        ttl.setObjectName("sectionTitle")
        hdr.addWidget(ttl)
        hdr.addStretch(1)
        hint = QLabel("Right-click for actions")
        theme_runtime.bind_style(hint, f'color: {theme_styles.MUTED}; font-size: 9px;')
        hdr.addWidget(hint)
        lay.addLayout(hdr)

        # Account list for auto rejoin
        self._ar_list = QListWidget()
        self._ar_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._ar_list.customContextMenuRequested.connect(self._ar_on_context_menu)
        lay.addWidget(self._ar_list, 1)
        QTimer.singleShot(0, self._ar_refresh_list) # defer

        bottom = QHBoxLayout() # Add / Start All / Stop All buttons
        bottom.setSpacing(6)
        _BTN_SS = f'QPushButton {{ text-align: center; color: {theme_styles.TEXT}; }}'
        add_btn = QPushButton("Add Account")
        theme_runtime.bind_style(add_btn, _BTN_SS)
        add_btn.clicked.connect(self._ar_on_add)
        start_all_btn = QPushButton("Start All")
        theme_runtime.bind_style(start_all_btn, _BTN_SS)
        start_all_btn.clicked.connect(self._ar_on_start_all)
        stop_all_btn = QPushButton("Stop All")
        theme_runtime.bind_style(stop_all_btn, _BTN_SS)
        stop_all_btn.clicked.connect(self._ar_on_stop_all)
        bottom.addWidget(add_btn, 1)
        bottom.addWidget(start_all_btn)
        bottom.addWidget(stop_all_btn)
        lay.addLayout(bottom)
        return panel

    def _build_headless_panel(self) -> QFrame: # Headless Manager
        panel = QFrame()
        panel.setObjectName("centerPanel")

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        ttl = QLabel("Headless Manager")
        ttl.setObjectName("sectionTitle")
        hdr.addWidget(ttl)
        hdr.addStretch(1)
        hint = QLabel("Right-click for actions")
        theme_runtime.bind_style(hint, f'color: {theme_styles.MUTED}; font-size: 9px;')
        hdr.addWidget(hint)
        lay.addLayout(hdr)

        desc = QLabel(
            "Hide Roblox windows while the clients keep running. "
            "Auto Hide accounts are hidden every time they open, even after Auto-Rejoin."
        )
        desc.setWordWrap(True)
        theme_runtime.bind_style(desc, f'color: {theme_styles.MUTED}; font-size: 11px;')
        lay.addWidget(desc)

        S = actions.load_ui_settings()
        self._headless_enable_chk = QCheckBox("Enable Headless Manager")
        self._headless_enable_chk.setChecked(bool(S.get("headless_manager_enabled", False)))
        self._headless_enable_chk.setToolTip(
            "Scan for running Roblox clients so their windows can be hidden or shown.\n"
            "Turning it off shows every hidden window again."
        )
        self._headless_enable_chk.toggled.connect(self._on_headless_enable_toggled)
        lay.addWidget(self._headless_enable_chk)

        self._headless_list = QListWidget()
        self._headless_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._headless_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._headless_list.customContextMenuRequested.connect(self._headless_on_context_menu)
        lay.addWidget(self._headless_list, 1)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(6)
        add_btn = QPushButton("Add Auto Hide Account")
        add_btn.setToolTip("Choose saved accounts whose windows are hidden every time they open")
        theme_runtime.bind_style(add_btn, f'QPushButton {{ text-align: center; color: {theme_styles.TEXT}; }}')
        add_btn.clicked.connect(self._headless_on_add_auto_hide)
        bottom.addWidget(add_btn, 1)
        bottom.addSpacing(10)
        interval_lbl = QLabel("Scan Interval")
        interval_tip = (
            "How often the Headless Manager looks for new Roblox windows.\n"
            "A longer interval uses less CPU but notices new clients later."
        )
        interval_lbl.setToolTip(interval_tip)
        bottom.addWidget(interval_lbl)
        self._headless_interval_spin = QSpinBox()
        self._headless_interval_spin.setRange(
            int(headless_manager_mod.SCAN_INTERVAL_MIN),
            int(headless_manager_mod.SCAN_INTERVAL_MAX),
        )
        self._headless_interval_spin.setValue(round(headless_manager_mod.get_scan_interval(S)))
        self._headless_interval_spin.setSuffix(" s")
        self._headless_interval_spin.setFixedWidth(80)
        self._headless_interval_spin.setToolTip(interval_tip)
        self._headless_interval_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._headless_interval_spin.valueChanged.connect(self._on_sett_headless_interval)
        bottom.addWidget(self._headless_interval_spin)
        lay.addLayout(bottom)
        return panel

    def _build_anti_afk_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("centerPanel")

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        ttl = QLabel("Anti-AFK")
        ttl.setObjectName("sectionTitle")
        hdr.addWidget(ttl)
        hdr.addStretch(1)
        self._afk_status_lbl = QLabel("Status: Stopped")
        theme_runtime.bind_style(self._afk_status_lbl, f'color: {theme_styles.MUTED}; font-size: 11px;')
        hdr.addWidget(self._afk_status_lbl)
        lay.addLayout(hdr)

        desc = QLabel(
            "Automatically sends key presses to all Roblox windows at set intervals to prevent AFK kicks."
        )
        desc.setWordWrap(True)
        theme_runtime.bind_style(desc, f'color: {theme_styles.MUTED}; font-size: 10px;')
        lay.addWidget(desc)

        # Enable checkbox
        self._afk_enabled_chk = QCheckBox("Enable Anti-AFK")
        theme_runtime.bind_style(self._afk_enabled_chk, f'QCheckBox {{ color: {theme_styles.TEXT}; font-size: 12px; font-weight: 700; }}')
        self._afk_enabled_chk.stateChanged.connect(self._on_afk_enabled_changed)
        lay.addWidget(self._afk_enabled_chk)

        debug_row = QHBoxLayout()
        debug_row.setContentsMargins(0, 0, 0, 0)
        self._afk_debug_btn = QPushButton("Trigger Anti-AFK Now")
        self._afk_debug_btn.setFixedHeight(26)
        theme_runtime.bind_style(self._afk_debug_btn, f"""
            QPushButton {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px 12px; border-radius: 0; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            QPushButton:disabled {{ color: {theme_styles.MUTED}; }}
            """)
        self._afk_debug_btn.clicked.connect(self._on_afk_debug_trigger)
        debug_row.addWidget(self._afk_debug_btn)
        debug_row.addStretch(1)
        lay.addLayout(debug_row)

        # Settings form
        form = QVBoxLayout()
        form.setContentsMargins(0, 8, 0, 0)
        form.setSpacing(10)

        # Action Key row
        row_key = QHBoxLayout()
        row_key.setSpacing(8)
        lbl_key = QLabel("Action Key:")
        theme_runtime.bind_style(lbl_key, f'color: {theme_styles.MUTED}; font-size: 11px; min-width: 80px;')
        row_key.addWidget(lbl_key)

        self._afk_key_btn = QPushButton("W")
        self._afk_key_btn.setFixedWidth(100)
        self._afk_key_btn.setFixedHeight(24)
        self._afk_key_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        theme_runtime.bind_style(self._afk_key_btn, f"""
            QPushButton {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; font-size: 11px; font-weight: 700; min-height: 24px; border-radius: 3px; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            QPushButton:focus {{ border: 1px solid {theme_styles.FG_ACCENT}; }}
            """)
        self._afk_key_btn.clicked.connect(self._on_afk_record_key)
        row_key.addWidget(self._afk_key_btn)

        self._afk_key_hint = QLabel("Click to record")
        theme_runtime.bind_style(self._afk_key_hint, f'color: {theme_styles.NOTE}; font-size: 10px;')
        self._afk_key_hint.hide()
        row_key.addWidget(self._afk_key_hint)
        row_key.addStretch(1)
        form.addLayout(row_key)

        # Press Count row
        row_press = QHBoxLayout()
        row_press.setSpacing(8)
        lbl_press = QLabel("Press Count:")
        theme_runtime.bind_style(lbl_press, f'color: {theme_styles.MUTED}; font-size: 11px; min-width: 80px;')
        row_press.addWidget(lbl_press)
        self._afk_press_spin = QSpinBox()
        self._afk_press_spin.setRange(1, 10)
        self._afk_press_spin.setValue(1)
        self._afk_press_spin.setFixedWidth(60)
        theme_runtime.bind_style(self._afk_press_spin, f"""
            QSpinBox {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px; border-radius: 3px; }}
            QSpinBox::up-button, QSpinBox::down-button {{ width: 0; height: 0; border: 0; }}
            """)
        self._afk_press_spin.valueChanged.connect(self._on_afk_setting_changed)
        row_press.addWidget(self._afk_press_spin)
        row_press.addStretch(1)
        form.addLayout(row_press)

        # Interval row
        row_interval = QHBoxLayout()
        row_interval.setSpacing(8)
        lbl_interval = QLabel("Interval (min):")
        theme_runtime.bind_style(lbl_interval, f'color: {theme_styles.MUTED}; font-size: 11px; min-width: 80px;')
        row_interval.addWidget(lbl_interval)
        self._afk_interval_spin = QSpinBox()
        self._afk_interval_spin.setRange(1, 120)
        self._afk_interval_spin.setValue(10)
        self._afk_interval_spin.setFixedWidth(60)
        theme_runtime.bind_style(self._afk_interval_spin, f"""
            QSpinBox {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px; border-radius: 3px; }}
            QSpinBox::up-button, QSpinBox::down-button {{ width: 0; height: 0; border: 0; }}
            """)
        self._afk_interval_spin.valueChanged.connect(self._on_afk_setting_changed)
        row_interval.addWidget(self._afk_interval_spin)
        row_interval.addStretch(1)
        form.addLayout(row_interval)

        # Tooltip checkbox
        self._afk_tooltip_chk = QCheckBox("Show countdown tooltip")
        self._afk_tooltip_chk.setChecked(True)
        theme_runtime.bind_style(self._afk_tooltip_chk, f'QCheckBox {{ color: {theme_styles.MUTED}; font-size: 11px; }}')
        self._afk_tooltip_chk.stateChanged.connect(self._on_afk_setting_changed)
        form.addWidget(self._afk_tooltip_chk)

        tooltip_preview_row = QHBoxLayout()
        tooltip_preview_row.setContentsMargins(0, 0, 0, 0)
        self._afk_tooltip_preview_btn = QPushButton("Show Tooltip")
        self._afk_tooltip_preview_btn.setFixedHeight(26)
        theme_runtime.bind_style(self._afk_tooltip_preview_btn, f"""
            QPushButton {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px 12px; border-radius: 0; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            """)
        self._afk_tooltip_preview_btn.clicked.connect(
            self._on_afk_tooltip_preview
        )
        tooltip_preview_row.addWidget(self._afk_tooltip_preview_btn)
        tooltip_preview_row.addStretch(1)
        form.addLayout(tooltip_preview_row)

        tooltip_size_row = QHBoxLayout()
        tooltip_size_row.setSpacing(8)
        tooltip_size_label = QLabel("Tooltip Size (%):")
        theme_runtime.bind_style(tooltip_size_label, f'color: {theme_styles.MUTED}; font-size: 11px; min-width: 80px;')
        tooltip_size_row.addWidget(tooltip_size_label)
        self._afk_tooltip_size_spin = QSpinBox()
        self._afk_tooltip_size_spin.setRange(50, 200)
        self._afk_tooltip_size_spin.setSingleStep(10)
        self._afk_tooltip_size_spin.setValue(100)
        self._afk_tooltip_size_spin.setFixedWidth(60)
        theme_runtime.bind_style(self._afk_tooltip_size_spin, f"""
            QSpinBox {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px; border-radius: 0; }}
            QSpinBox::up-button, QSpinBox::down-button {{ width: 0; height: 0; border: 0; }}
            """)
        self._afk_tooltip_size_spin.valueChanged.connect(
            self._on_afk_tooltip_size_changed
        )
        tooltip_size_row.addWidget(self._afk_tooltip_size_spin)
        tooltip_size_row.addStretch(1)
        form.addLayout(tooltip_size_row)

        lay.addLayout(form)
        lay.addStretch(1)

        self._load_afk_settings()

        # Install event filter for key recording
        self._key_grab_active = False
        self._afk_key_btn.installEventFilter(self)

        self._afk_tooltip = _FloatingTooltip()
        self._afk_tooltip.set_size_percent(self._afk_tooltip_size)
        self._afk_tooltip.hide()
        self._afk_tooltip_preview_visible = False

        actions.set_afk_tooltip_callback(self._on_afk_tooltip_emit)

        return panel

    def _load_afk_settings(self):
        saved = actions.load_ui_settings()
        self._afk_key = saved.get("anti_afk_key", "w")
        self._afk_press_count = saved.get("anti_afk_press_count", 1)
        self._afk_interval = saved.get("anti_afk_interval", 10)
        self._afk_tooltip_enabled = saved.get("anti_afk_tooltip_enabled", True)
        self._afk_tooltip_size = saved.get("anti_afk_tooltip_size", 100)
        self._afk_enabled = saved.get("anti_afk_enabled", False)

        self._afk_key_btn.setText(self._afk_key.upper())
        self._afk_press_spin.setValue(int(self._afk_press_count))
        self._afk_interval_spin.setValue(int(self._afk_interval))
        self._afk_tooltip_chk.setChecked(bool(self._afk_tooltip_enabled))
        self._afk_tooltip_size_spin.setValue(
            max(50, min(200, int(self._afk_tooltip_size)))
        )
        self._afk_enabled_chk.setChecked(bool(self._afk_enabled))
        self._update_afk_status()

    def _on_afk_setting_changed(self):
        self._afk_key = self._afk_key_btn.text().lower()
        self._afk_press_count = self._afk_press_spin.value()
        self._afk_interval = self._afk_interval_spin.value()
        self._afk_tooltip_enabled = self._afk_tooltip_chk.isChecked()
        self._save_afk_settings()
        if (
            getattr(self, "_afk_enabled", False)
            and self._afk_enabled_chk.isChecked()
        ):
            actions.start_anti_afk(
                self._afk_key,
                self._afk_press_count,
                self._afk_interval,
                self._afk_tooltip_enabled,
            )

    def _on_afk_record_key(self):
        self._afk_key_btn.setText("...")
        self._afk_key_hint.show()
        self._afk_key_btn.setFocus()
        self._key_grab_active = True

    def _on_afk_debug_trigger(self):
        actions.trigger_anti_afk()

    def _show_afk_tooltip_preview(self):
        cursor = QCursor.pos()
        self._afk_tooltip.show_message(
            "Anti-AFK Maintenance in 30s",
            cursor.x(),
            cursor.y(),
        )

    def _on_afk_tooltip_preview(self):
        self._afk_tooltip_preview_visible = not self._afk_tooltip_preview_visible
        if self._afk_tooltip_preview_visible:
            self._afk_tooltip_preview_btn.setText("Hide Tooltip")
            self._show_afk_tooltip_preview()
        else:
            self._afk_tooltip_preview_btn.setText("Show Tooltip")
            self._afk_tooltip.hide()

    def _on_afk_tooltip_size_changed(self, value):
        self._afk_tooltip_size = int(value)
        actions.save_ui_setting("anti_afk_tooltip_size", self._afk_tooltip_size)
        if hasattr(self, "_afk_tooltip"):
            self._afk_tooltip.set_size_percent(self._afk_tooltip_size)
            if getattr(self, "_afk_tooltip_preview_visible", False):
                self._show_afk_tooltip_preview()

    def _on_afk_tooltip_emit(self, message, x, y):
        self._bridge.afk_tooltip.emit(message, x, y)

    def _on_afk_tooltip_signal(self, message, x, y):
        if message is None:
            if self._afk_tooltip_preview_visible:
                self._show_afk_tooltip_preview()
            else:
                self._afk_tooltip.hide()
        else:
            self._afk_tooltip.show_message(message, x, y)

    def eventFilter(self, obj, event): # Handle key recording via event filter on the key button
        if obj == self._afk_key_btn and self._key_grab_active:
            if event.type() == event.Type.KeyPress:
                key_code = event.key()
                modifiers = event.modifiers()

                if key_code == Qt.Key_Escape:
                    self._key_grab_active = False
                    self._afk_key_hint.hide()
                    self._afk_key_btn.setText(self._afk_key.upper())
                    return True

                key_text = ""

                char_text = event.text().upper()
                if char_text and len(char_text) == 1 and char_text.isalpha():
                    key_text = char_text
                elif char_text and len(char_text) == 1 and char_text.isdigit():
                    key_text = char_text

                if not key_text:
                    key_map = {
                        Qt.Key_Space: "SPACE",
                        Qt.Key_Tab: "TAB",
                        Qt.Key_Backspace: "BACKSPACE",
                        Qt.Key_Return: "ENTER",
                        Qt.Key_Enter: "NUMPADENTER",
                        Qt.Key_Delete: "DELETE",
                        Qt.Key_Insert: "INSERT",
                        Qt.Key_Home: "HOME",
                        Qt.Key_End: "END",
                        Qt.Key_PageUp: "PGUP",
                        Qt.Key_PageDown: "PGDOWN",
                        Qt.Key_Down: "DOWN",
                        Qt.Key_Left: "LEFT",
                        Qt.Key_Right: "RIGHT",
                        Qt.Key_Up: "UP",

                        Qt.Key_F1: "F1", Qt.Key_F2: "F2", Qt.Key_F3: "F3",
                        Qt.Key_F4: "F4", Qt.Key_F5: "F5", Qt.Key_F6: "F6",
                        Qt.Key_F7: "F7", Qt.Key_F8: "F8", Qt.Key_F9: "F9",
                        Qt.Key_F10: "F10", Qt.Key_F11: "F11", Qt.Key_F12: "F12",

                        Qt.Key_Shift: "SHIFT",
                        Qt.Key_Control: "CTRL",
                        Qt.Key_Alt: "ALT",
                        Qt.Key_Meta: "WIN",
                        Qt.Key_AltGr: "ALTGR",

                        Qt.Key_CapsLock: "CAPSLOCK",
                        Qt.Key_NumLock: "NUMLOCK",
                        Qt.Key_ScrollLock: "SCROLLLOCK",

                        Qt.Key_Minus: "-",
                        Qt.Key_Equal: "=",
                        Qt.Key_BracketLeft: "[",
                        Qt.Key_BracketRight: "]",
                        Qt.Key_Backslash: "\\",
                        Qt.Key_Semicolon: ";",
                        Qt.Key_QuoteLeft: "'",
                        Qt.Key_Comma: ",",
                        Qt.Key_Period: ".",
                        Qt.Key_Slash: "/",
                        Qt.Key_QuoteLeft: "`",

                        Qt.Key_A: "A", Qt.Key_B: "B", Qt.Key_C: "C",
                        Qt.Key_D: "D", Qt.Key_E: "E", Qt.Key_F: "F",
                        Qt.Key_G: "G", Qt.Key_H: "H", Qt.Key_I: "I",
                        Qt.Key_J: "J", Qt.Key_K: "K", Qt.Key_L: "L",
                        Qt.Key_M: "M", Qt.Key_N: "N", Qt.Key_O: "O",
                        Qt.Key_P: "P", Qt.Key_Q: "Q", Qt.Key_R: "R",
                        Qt.Key_S: "S", Qt.Key_T: "T", Qt.Key_U: "U",
                        Qt.Key_V: "V", Qt.Key_W: "W", Qt.Key_X: "X",
                        Qt.Key_Y: "Y", Qt.Key_Z: "Z",
                        Qt.Key_0: "0", Qt.Key_1: "1", Qt.Key_2: "2",
                        Qt.Key_3: "3", Qt.Key_4: "4", Qt.Key_5: "5",
                        Qt.Key_6: "6", Qt.Key_7: "7", Qt.Key_8: "8",
                        Qt.Key_9: "9",
                    }
                    key_text = key_map.get(key_code, "")

                    if not key_text and Qt.Key_0 <= key_code <= Qt.Key_9:
                        if modifiers & Qt.KeyboardModifier.KeypadModifier:
                            key_text = f"NUMPAD{chr(key_code)}"

                if key_text:
                    self._afk_key = key_text.lower()
                    self._afk_key_btn.setText(key_text)
                    self._afk_key_hint.hide()
                    self._key_grab_active = False
                    self._on_afk_setting_changed()
                else:
                    self._key_grab_active = False
                    self._afk_key_hint.hide()
                    self._afk_key_btn.setText(self._afk_key.upper())
                return True

            elif event.type() == QEvent.MouseButtonPress:
                button = event.button()

                mouse_map = {
                    Qt.LeftButton: "LMB",
                    Qt.RightButton: "RMB",
                    Qt.MiddleButton: "MMB",
                    Qt.BackButton: "MBACK",
                    Qt.ForwardButton: "MFWD",
                }

                key_text = mouse_map.get(button)

                if key_text:
                    self._afk_key = key_text.lower()
                    self._afk_key_btn.setText(key_text)
                    self._afk_key_hint.hide()
                    self._key_grab_active = False
                    self._on_afk_setting_changed()
                return True
        return super().eventFilter(obj, event)

    def _on_afk_enabled_changed(self, state):
        self._afk_enabled = (state == Qt.CheckState.Checked.value)
        self._save_afk_settings()
        self._update_afk_status()
        if self._afk_enabled:
            actions.start_anti_afk(
                self._afk_key,
                self._afk_press_count,
                self._afk_interval,
                self._afk_tooltip_enabled,
            )
        else:
            actions.stop_anti_afk()

    def _update_afk_status(self):
        status = "Running" if self._afk_enabled else "Stopped"
        color = self._AR_ACTIVE_COLOR if self._afk_enabled else self._AR_INACTIVE_COLOR
        self._afk_status_lbl.setText(f"Status: {status}")
        theme_runtime.bind_style(self._afk_status_lbl, f'color: {color}; font-size: 11px;')
        self._afk_debug_btn.setEnabled(self._afk_enabled)

    def _save_afk_settings(self):
        actions.save_ui_setting("anti_afk_key", self._afk_key)
        actions.save_ui_setting("anti_afk_press_count", self._afk_press_count)
        actions.save_ui_setting("anti_afk_interval", self._afk_interval)
        actions.save_ui_setting("anti_afk_tooltip_enabled", self._afk_tooltip_enabled)
        actions.save_ui_setting("anti_afk_tooltip_size", self._afk_tooltip_size)
        actions.save_ui_setting("anti_afk_enabled", self._afk_enabled)

    def _build_multi_roblox_panel(self) -> QFrame: # Multi Roblox
        panel = QFrame()
        panel.setObjectName("centerPanel")

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        ttl = QLabel("Multi Roblox")
        ttl.setObjectName("sectionTitle")
        hdr.addWidget(ttl)
        hdr.addStretch(1)
        self._mr_status_lbl = QLabel("Status: Disabled")
        theme_runtime.bind_style(self._mr_status_lbl, 'color: @RAM_ERROR@; font-size: 11px;')
        hdr.addWidget(self._mr_status_lbl)
        lay.addLayout(hdr)

        desc = QLabel(
            "Allows multiple Roblox instances to run simultaneously. "
            "Choose Default (mutex) or Handle64 (Sysinternals) method."
        )
        desc.setWordWrap(True)
        theme_runtime.bind_style(desc, f'color: {theme_styles.MUTED}; font-size: 10px;')
        lay.addWidget(desc)

        # Enable checkbox
        self._mr_enabled_chk = QCheckBox("Enable Multi Roblox")
        theme_runtime.bind_style(self._mr_enabled_chk, f'QCheckBox {{ color: {theme_styles.TEXT}; font-size: 12px; font-weight: 700; }}')
        self._mr_enabled_chk.stateChanged.connect(self._on_mr_enabled_changed)
        lay.addWidget(self._mr_enabled_chk)

        # Settings form
        form = QVBoxLayout()
        form.setContentsMargins(0, 8, 0, 0)
        form.setSpacing(10)

        # Method row
        row_method = QHBoxLayout()
        row_method.setSpacing(8)
        lbl_method = QLabel("Method:")
        theme_runtime.bind_style(lbl_method, f'color: {theme_styles.MUTED}; font-size: 11px; min-width: 80px;')
        row_method.addWidget(lbl_method)

        self._mr_default_radio = QRadioButton("Default")
        theme_runtime.bind_style(self._mr_default_radio, f'QRadioButton {{ color: {theme_styles.TEXT}; font-size: 11px; }}')
        self._mr_default_radio.setToolTip(
            "Uses a Windows mutex (ROBLOX_singletonEvent) to allow multiple\n"
            "Roblox instances. Works without administrator rights.\n"
            "Also applies the Error 773 (cookie lock) fix automatically."
        )
        self._mr_default_radio.toggled.connect(self._on_mr_method_changed)
        row_method.addWidget(self._mr_default_radio)

        self._mr_handle64_radio = QRadioButton("Handle64")
        theme_runtime.bind_style(self._mr_handle64_radio, f'QRadioButton {{ color: {theme_styles.TEXT}; font-size: 11px; }}')
        self._mr_handle64_radio.setToolTip(
            "Uses handle64.exe (Sysinternals) to close the singleton handle\n"
            "in each Roblox process as it launches. More reliable but\n"
            "REQUIRES administrator privileges and handle64.exe to be present."
        )
        self._mr_handle64_radio.toggled.connect(self._on_mr_method_changed)
        row_method.addWidget(self._mr_handle64_radio)
        row_method.addStretch(1)
        form.addLayout(row_method)

        # Handle64 status row
        row_h64 = QHBoxLayout()
        row_h64.setSpacing(8)
        lbl_h64 = QLabel("Handle64:")
        theme_runtime.bind_style(lbl_h64, f'color: {theme_styles.MUTED}; font-size: 11px; min-width: 80px;')
        row_h64.addWidget(lbl_h64)

        self._mr_h64_status_lbl = QLabel()
        theme_runtime.bind_style(self._mr_h64_status_lbl, f'color: {theme_styles.MUTED}; font-size: 10px;')
        row_h64.addWidget(self._mr_h64_status_lbl)

        self._mr_dl_btn = QPushButton("Download Handle64")
        self._mr_dl_btn.setToolTip(
            "Downloads handle64.exe from Sysinternals (Microsoft)\n"
            "and saves it to the AccountManagerData folder."
        )
        self._mr_dl_btn.setFixedHeight(24)
        theme_runtime.bind_style(self._mr_dl_btn, f"""
            QPushButton {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; padding: 2px 8px; font-size: 11px; color: {theme_styles.TEXT}; border-radius: 3px; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            QPushButton:disabled {{ color: {theme_styles.MUTED}; }}
            """)
        self._mr_dl_btn.clicked.connect(self._on_mr_download_handle64)
        row_h64.addWidget(self._mr_dl_btn)
        row_h64.addStretch(1)
        form.addLayout(row_h64)

        lay.addLayout(form)
        lay.addStretch(1)

        # Load saved state
        self._load_mr_settings()
        return panel

    def _is_admin(self) -> bool:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    def _load_mr_settings(self):
        saved = actions.load_ui_settings()
        self._mr_method = saved.get("multi_roblox_method", "default")
        self._mr_enabled = saved.get("multi_roblox_enabled", False)

        handle64_available = bool(actions.find_handle64())
        self._mr_handle64_radio.setEnabled(handle64_available)

        self._mr_handle64_radio.blockSignals(True)
        self._mr_default_radio.blockSignals(True)
        if self._mr_method == "handle64" and handle64_available:
            self._mr_handle64_radio.setChecked(True)
        else:
            if self._mr_method == "handle64" and not handle64_available:
                self._mr_method = "default"
                actions.save_ui_setting("multi_roblox_method", "default")
            self._mr_default_radio.setChecked(True)
        self._mr_handle64_radio.blockSignals(False)
        self._mr_default_radio.blockSignals(False)

        self._mr_enabled_chk.blockSignals(True)
        self._mr_enabled_chk.setChecked(self._mr_enabled)
        self._mr_enabled_chk.blockSignals(False)
        self._update_mr_h64_status()
        self._update_mr_status()

    def _restore_multi_roblox(self) -> None:
        # Called after the splash finishes and app.exec() starts.
        if self._mr_enabled:
            self._start_multi_roblox()

    def _update_mr_h64_status(self):
        path = actions.find_handle64()
        if path:
            self._mr_h64_status_lbl.setText("[handle64 found]")
            theme_runtime.bind_style(self._mr_h64_status_lbl, 'color: @RAM_SUCCESS@; font-size: 10px;')
            self._mr_handle64_radio.setEnabled(True)
            self._mr_dl_btn.setText("Downloaded")
            self._mr_dl_btn.setEnabled(False)
        else:
            self._mr_h64_status_lbl.setText("[handle64 not found]")
            theme_runtime.bind_style(self._mr_h64_status_lbl, 'color: @RAM_ERROR@; font-size: 10px;')
            self._mr_handle64_radio.setEnabled(False)
            self._mr_dl_btn.setText("Download Handle64")
            self._mr_dl_btn.setEnabled(True)

    def _on_mr_method_changed(self, checked: bool = False):
        if not checked:
            return
        if self._mr_handle64_radio.isChecked():
            if not self._is_admin():
                self._mr_method = "handle64"
                actions.save_ui_setting("multi_roblox_method", self._mr_method)
                if self._mr_ask_restart_as_admin():
                    return
                self._mr_default_radio.blockSignals(True)
                self._mr_handle64_radio.blockSignals(True)
                self._mr_default_radio.setChecked(True)
                self._mr_default_radio.blockSignals(False)
                self._mr_handle64_radio.blockSignals(False)
                self._mr_method = "default"
                actions.save_ui_setting("multi_roblox_method", self._mr_method)
                if self._mr_enabled:
                    self._stop_multi_roblox()
                    self._start_multi_roblox()
                return
            self._mr_method = "handle64"
        else:
            self._mr_method = "default"
        actions.save_ui_setting("multi_roblox_method", self._mr_method)
        if self._mr_enabled:
            self._stop_multi_roblox()
            self._start_multi_roblox()
        else:
            self._update_mr_status()

    def _on_mr_enabled_changed(self, state):
        try:
            self._mr_enabled = (state == Qt.CheckState.Checked.value)
            actions.save_ui_setting("multi_roblox_enabled", self._mr_enabled)

            if self._mr_enabled:
                QTimer.singleShot(0, self._start_multi_roblox)
            else:
                self._stop_multi_roblox()

            self._update_mr_status()

        except Exception as e:
            print(f"Error in _on_mr_enabled_changed: {e}")

    def _start_multi_roblox(self):
        if getattr(self, "_admin_restart_pending", False):
            return
        if actions.is_multi_roblox_running(self._mr_method):
            self._update_mr_status()
            return

        if self._mr_method == "default":
            roblox_running = actions.is_roblox_running()
            if roblox_running:
                reply = QMessageBox.question(
                    self,
                    "Multi Roblox",
                    "Roblox is currently running.\n"
                    "Multi Roblox (default) must be enabled before Roblox starts.\n"
                    "Do you want to close all Roblox processes now?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                )
                if reply == QMessageBox.StandardButton.Yes:
                    actions.kill_roblox()
                    self._wait_for_roblox_exit(3.0, self._finish_start_multi_roblox)
                    return
                else:
                    self._mr_enabled = False
                    self._mr_enabled_chk.blockSignals(True)
                    self._mr_enabled_chk.setChecked(False)
                    self._mr_enabled_chk.blockSignals(False)
                    actions.save_ui_setting("multi_roblox_enabled", False)
                    self._update_mr_status()
                    return

        self._finish_start_multi_roblox()

    def _wait_for_roblox_exit(self, timeout: float, on_done) -> None:
        deadline = time.monotonic() + timeout
        timer = QTimer(self)
        timer.setInterval(200)

        def _check() -> None:
            if actions.is_roblox_running() and time.monotonic() < deadline:
                return
            timer.stop()
            timer.deleteLater()
            on_done()

        timer.timeout.connect(_check)
        timer.start()

    def _finish_start_multi_roblox(self) -> None:
        ok, msg = actions.enable_multi_roblox(self._mr_method)
        if not ok:
            if msg == "NEEDS_ADMIN":
                if self._mr_ask_restart_as_admin():
                    return
            elif msg == "ROBLOX_RUNNING":
                QMessageBox.critical(
                    self,
                    "Multi Roblox",
                    "Roblox is still running. Close all Roblox clients before enabling Multi Roblox.",
                )
            elif msg == "ROBLOX_LAUNCH_IN_PROGRESS":
                QMessageBox.critical(
                    self,
                    "Multi Roblox",
                    "A Roblox launch is still in progress. Wait for it to finish, "
                    "then try enabling Multi Roblox again.",
                )
            elif msg == "HANDLE64_NOT_FOUND":
                QMessageBox.critical(
                    self,
                    "Multi Roblox",
                    "Handle64 was not found. Download Handle64 before enabling this mode.",
                )
            elif msg == "ROBLOX_COOKIES_LOCK_FAILED":
                QMessageBox.critical(
                    self,
                    "Multi Roblox",
                    "The shared Roblox login data could not be protected. "
                    "Close all Roblox clients and try again. See the Console for details.",
                )
            elif msg == "HANDLE64_UNVERIFIED":
                QMessageBox.critical(
                    self,
                    "Multi Roblox",
                    "The Handle64 file is not signed by Microsoft, so it was not run "
                    "with administrator rights. Delete it and download Handle64 again.",
                )
            elif msg == "MUTEX_CREATE_FAILED":
                QMessageBox.critical(
                    self,
                    "Multi Roblox",
                    "Windows could not create the Roblox singleton mutex. "
                    "Check the console for the Windows error code.",
                )
            else:
                QMessageBox.critical(
                    self,
                    "Multi Roblox",
                    f"Multi Roblox could not be started.\n\n{msg}",
                )
            self._mr_enabled = False
            self._mr_enabled_chk.blockSignals(True)
            self._mr_enabled_chk.setChecked(False)
            self._mr_enabled_chk.blockSignals(False)
            actions.save_ui_setting("multi_roblox_enabled", False)
            self._update_mr_status()
        else:
            self._update_mr_status()

    def _mr_ask_restart_as_admin(self) -> bool:
        if self._admin_restart_pending:
            return True
        reply = QMessageBox.question(
            self,
            "Administrator Required",
            "The program is not running as administrator.\n\n"
            "Handle64 mode requires administrator privileges.\n\n"
            "Do you want to relaunch the app as administrator?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                if getattr(sys, "frozen", False):
                    arguments = sys.argv[1:]
                else:
                    arguments = [os.path.abspath(sys.argv[0]), *sys.argv[1:]]
                params = subprocess.list2cmdline([*arguments, "--data-dir", get_data_dir()])
                launch = ctypes.windll.shell32.ShellExecuteW
                launch.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                   ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
                launch.restype = ctypes.c_void_p
                result = launch(int(self.winId()), "runas", sys.executable, params, os.getcwd(), 1)
                if not result or result <= 32:
                    raise OSError(f"Windows did not start the elevated app (code {result or 0}).")
                self._admin_restart_pending = True
                self.hide()
                QApplication.quit()
                return True
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to restart as administrator:\n{e}")
        return False

    def _stop_multi_roblox(self):
        actions.disable_multi_roblox()
        self._update_mr_status()

    def _update_mr_status(self):
        method_str = "Handle64" if getattr(self, "_mr_method", "default") == "handle64" else "Default"
        running = actions.is_multi_roblox_running(getattr(self, "_mr_method", "default"))
        if running:
            self._mr_status_lbl.setText(f"Status: Running ({method_str})")
            theme_runtime.bind_style(self._mr_status_lbl, 'color: @RAM_SUCCESS@; font-size: 11px;')
        else:
            self._mr_status_lbl.setText("Status: Disabled")
            theme_runtime.bind_style(self._mr_status_lbl, 'color: @RAM_ERROR@; font-size: 11px;')

    def _on_mr_download_handle64(self):
        self._mr_dl_btn.setText("Downloading...")
        self._mr_dl_btn.setEnabled(False)

        def _thread():
            ok = actions.download_handle64()
            self._bridge.mr_download_done.emit(ok)

        threading.Thread(target=_thread, daemon=True).start()

    def _build_settings_panel(self) -> QFrame: # Settings panel
        panel = QFrame()
        panel.setObjectName("centerPanel")

        root_lay = QHBoxLayout(panel)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # Left category list
        cat_panel = QFrame()
        cat_panel.setObjectName('settingsNavSurface')
        cat_panel.setFixedWidth(120)
        theme_runtime.bind_style(cat_panel, f'QFrame {{ background: {theme_styles.BG}; border-right: 1px solid {theme_styles.LINE}; }}')
        cat_lay = QVBoxLayout(cat_panel)
        cat_lay.setContentsMargins(0, 10, 0, 10)
        cat_lay.setSpacing(2)

        cat_header = QLabel("Settings")
        theme_runtime.bind_style(cat_header, f'color: {theme_styles.MUTED}; font-size: 9px; font-weight: 700; letter-spacing: 0.5px; padding: 0 10px 6px 10px;')
        cat_lay.addWidget(cat_header)

        # Right stacked content
        content_stack = QStackedWidget()
        theme_runtime.bind_style(content_stack, 'background: transparent;')

        CATEGORIES = ["General", "Roblox", "Themes", "Misc", "Developer", "Donations"]
        cat_buttons: list[QPushButton] = []

        def _switch_cat(idx: int):
            content_stack.setCurrentIndex(idx)
            motion.fade_in(content_stack.currentWidget(), enabled=self._animations_on)
            for i, b in enumerate(cat_buttons):
                b.setChecked(i == idx)

        for i, name in enumerate(CATEGORIES):
            btn = QPushButton(name)
            btn.setObjectName("navTab")
            btn.setCheckable(True)
            btn.setChecked(i == 0)
            btn.clicked.connect(lambda _=False, idx=i: _switch_cat(idx))
            cat_lay.addWidget(btn)
            cat_buttons.append(btn)

        cat_lay.addStretch(1)

        root_lay.addWidget(cat_panel)
        root_lay.addWidget(content_stack, 1)

        # Shared helpers
        def _scrollable() -> tuple[QScrollArea, QVBoxLayout]:
            sa = QScrollArea()
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.Shape.NoFrame)
            sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            theme_runtime.bind_style(sa, 'QScrollArea { background: transparent; border: none; }')
            w = QWidget()
            theme_runtime.bind_style(w, 'background: transparent;')
            lay = QVBoxLayout(w)
            lay.setContentsMargins(16, 14, 16, 14)
            lay.setSpacing(6)
            sa.setWidget(w)
            return sa, lay

        S = actions.load_ui_settings() # Snapshot for initial values

        def _chk(key, label: str, tip: str, default=False,
                 on_change=None) -> QCheckBox:
            cb = QCheckBox(label)
            cb.setChecked(S.get(key, default) if key is not None else False)
            cb.setToolTip(tip)
            def _h(state):
                val = (state == Qt.CheckState.Checked.value)
                if key is not None:
                    actions.save_ui_setting(key, val)
                if on_change:
                    on_change(val)
            cb.stateChanged.connect(_h)
            return cb

        def _sec(title: str) -> QLabel:
            lbl = QLabel(title)
            theme_runtime.bind_style(lbl, f'color: {theme_styles.MUTED}; font-size: 9px; font-weight: 700; letter-spacing: 0.5px; margin-top: 8px;')
            return lbl

        def _sub_indent(widget, px=18):
            row = QHBoxLayout()
            row.setContentsMargins(px, 0, 0, 0)
            row.addWidget(widget)
            return row

        # General (Page 0)
        sa, f = _scrollable()
        content_stack.addWidget(sa)

        f.addWidget(_sec("WINDOW"))
        self._sett_topmost_chk = _chk(
            "enable_topmost", "Always on Top",
            "Keep this window above all other windows.\n"
            "Useful when managing accounts alongside other apps.",
            on_change=self._on_sett_topmost,
        )
        f.addWidget(self._sett_topmost_chk)

        self._sett_tray_chk = _chk(
            "hide_to_system_tray", "Hide to System Tray",
            "Keep Evanovar RAM running in the system tray when the main window is closed.\n"
            "Use the tray icon to show the window again or exit the application.",
            on_change=self._on_sett_tray,
        )
        f.addWidget(self._sett_tray_chk)

        self._sett_animations_chk = _chk(
            "ui_animations", "Smooth Animations",
            "Fade between pages and highlight buttons when you point at or click them.\n"
            "Turned off automatically when Windows animations are off. Takes effect on the next start.",
            default=True,
        )
        f.addWidget(self._sett_animations_chk)

        self._sett_splash_chk = _chk(
            "startup_splash", "Show Loading Screen",
            "Show a small loading screen while the application starts.\n"
            "Takes effect on the next start.",
            default=True,
        )
        f.addWidget(self._sett_splash_chk)

        f.addWidget(_sec("LAUNCH"))
        self._sett_confirm_chk = _chk(
            "confirm_before_launch", "Confirm Before Launch",
            "Show a confirmation prompt before any Roblox join/launch action.\n"
            "Prevents accidental launches.",
        )
        f.addWidget(self._sett_confirm_chk)

        launch_delay_row = QHBoxLayout()
        launch_delay_row.setContentsMargins(0, 0, 0, 0)
        launch_delay_label = QLabel("Launch Delay")
        launch_delay_label.setToolTip(
            "Wait this long between accounts during bulk launches.\n"
            "Set to 0 to disable the additional delay."
        )
        launch_delay_row.addWidget(launch_delay_label)
        launch_delay_row.addStretch(1)
        self._sett_launch_delay_spin = QDoubleSpinBox()
        self._sett_launch_delay_spin.setRange(0.0, 300.0)
        self._sett_launch_delay_spin.setDecimals(1)
        self._sett_launch_delay_spin.setSingleStep(0.5)
        self._sett_launch_delay_spin.setValue(
            actions.get_launch_delay_seconds(S)
        )
        self._sett_launch_delay_spin.setSuffix(" s")
        self._sett_launch_delay_spin.setFixedWidth(80)
        self._sett_launch_delay_spin.setButtonSymbols(
            QDoubleSpinBox.ButtonSymbols.NoButtons
        )
        self._sett_launch_delay_spin.valueChanged.connect(
            lambda value: actions.save_ui_setting(
                "launch_delay_seconds",
                round(float(value), 1),
            )
        )
        launch_delay_row.addWidget(self._sett_launch_delay_spin)
        f.addLayout(launch_delay_row)

        f.addWidget(_sec("ACCOUNTS LIST"))
        self._sett_multisel_chk = _chk(
            "enable_multi_select", "Multi-Select (Ctrl / Shift + Click)",
            "Allow selecting multiple accounts simultaneously.\n"
            "Enables batch join, launch, and removal.",
            on_change=self._on_sett_multi_select,
        )
        f.addWidget(self._sett_multisel_chk)

        self._sett_cookie_check_chk = _chk(
            "validate_cookies_on_startup", "Check Cookies on Startup",
            "Check every saved account cookie with Roblox shortly after the app starts.\n"
            "Turn this off to avoid the background requests. Takes effect on the next start.",
            default=True,
        )
        f.addWidget(self._sett_cookie_check_chk)

        cookie_delay_row = QHBoxLayout()
        cookie_delay_row.setContentsMargins(0, 0, 0, 0)
        cookie_delay_label = QLabel("Cookie Check Delay")
        cookie_delay_label.setToolTip(
            "Wait this long between accounts while checking cookies.\n"
            "Raise it if Roblox rate limits the check. Takes effect on the next start."
        )
        cookie_delay_row.addWidget(cookie_delay_label)
        cookie_delay_row.addStretch(1)
        self._sett_cookie_delay_spin = QDoubleSpinBox()
        self._sett_cookie_delay_spin.setRange(
            self._cv_mod.MIN_DELAY, self._cv_mod.MAX_DELAY
        )
        self._sett_cookie_delay_spin.setDecimals(1)
        self._sett_cookie_delay_spin.setSingleStep(0.5)
        self._sett_cookie_delay_spin.setValue(self._cv_mod.get_validation_delay(S))
        self._sett_cookie_delay_spin.setSuffix(" s")
        self._sett_cookie_delay_spin.setFixedWidth(80)
        self._sett_cookie_delay_spin.setButtonSymbols(
            QDoubleSpinBox.ButtonSymbols.NoButtons
        )
        self._sett_cookie_delay_spin.valueChanged.connect(
            lambda value: actions.save_ui_setting(
                "cookie_validation_delay_seconds",
                round(float(value), 1),
            )
        )
        cookie_delay_row.addWidget(self._sett_cookie_delay_spin)
        f.addLayout(cookie_delay_row)

        import_browsers_row = QHBoxLayout()
        import_browsers_row.setContentsMargins(0, 0, 0, 0)
        import_browsers_label = QLabel("Import Browsers at Once")
        import_browsers_label.setToolTip(
            "How many browser windows User:Pass import opens together.\n"
            "Lower it on slower computers or if logins fail when many windows open."
        )
        import_browsers_row.addWidget(import_browsers_label)
        import_browsers_row.addStretch(1)
        self._sett_import_browsers_spin = QSpinBox()
        self._sett_import_browsers_spin.setRange(
            actions.IMPORT_BATCH_MIN, actions.IMPORT_BATCH_MAX
        )
        self._sett_import_browsers_spin.setValue(actions.get_import_batch_size(S))
        self._sett_import_browsers_spin.setFixedWidth(80)
        self._sett_import_browsers_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._sett_import_browsers_spin.valueChanged.connect(
            lambda value: actions.save_ui_setting(actions.IMPORT_BATCH_SETTING, int(value))
        )
        import_browsers_row.addWidget(self._sett_import_browsers_spin)
        f.addLayout(import_browsers_row)

        f.addWidget(_sec("SYSTEM"))
        self._sett_update_chk = _chk(
            "check_updates_on_startup", "Check for Updates on Startup",
            "Automatically check GitHub for a newer version when the app launches.\n"
            "An update window will appear if a newer release is found.",
        )
        self._sett_update_chk.setChecked(
            actions.load_ui_settings().get("check_updates_on_startup", True)
        )
        f.addWidget(self._sett_update_chk)

        self._sett_update_now_btn = QPushButton("Check for Updates Now")
        self._sett_update_now_btn.setToolTip(
            "Look for a newer version on GitHub right now, including one you skipped."
        )
        self._sett_update_now_btn.clicked.connect(self._on_check_updates_now)
        f.addWidget(self._sett_update_now_btn)

        log_retention_row = QHBoxLayout()
        log_retention_row.setContentsMargins(0, 0, 0, 0)
        log_retention_label = QLabel("Log Files to Keep")
        log_retention_label.setToolTip(
            "Keep this many of the newest session, crash, hang and update logs.\n"
            "Older ones are deleted when the application starts. Set to 0 to keep everything."
        )
        log_retention_row.addWidget(log_retention_label)
        log_retention_row.addStretch(1)
        self._sett_log_retention_spin = QSpinBox()
        self._sett_log_retention_spin.setRange(0, 1000)
        self._sett_log_retention_spin.setValue(diagnostics.get_log_retention())
        self._sett_log_retention_spin.setFixedWidth(80)
        self._sett_log_retention_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._sett_log_retention_spin.valueChanged.connect(
            lambda value: actions.save_ui_setting("log_retention_count", int(value))
        )
        log_retention_row.addWidget(self._sett_log_retention_spin)
        f.addLayout(log_retention_row)

        avatar_cache_row = QHBoxLayout()
        avatar_cache_row.setContentsMargins(0, 0, 0, 0)
        avatar_cache_label = QLabel("Refresh Avatars After")
        avatar_cache_label.setToolTip(
            "Download an account's avatar again once the saved copy is this many days old.\n"
            "Set to 0 to keep saved avatars forever. Applies the next time avatars load."
        )
        avatar_cache_row.addWidget(avatar_cache_label)
        avatar_cache_row.addStretch(1)
        self._sett_avatar_cache_spin = QSpinBox()
        self._sett_avatar_cache_spin.setRange(0, 365)
        self._sett_avatar_cache_spin.setValue(avatars.get_cache_days())
        self._sett_avatar_cache_spin.setSuffix(" days")
        self._sett_avatar_cache_spin.setFixedWidth(80)
        self._sett_avatar_cache_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._sett_avatar_cache_spin.valueChanged.connect(
            lambda value: actions.save_ui_setting(avatars.CACHE_DAYS_SETTING, int(value))
        )
        avatar_cache_row.addWidget(self._sett_avatar_cache_spin)
        f.addLayout(avatar_cache_row)

        # Start Menu shortcut
        self._sett_startmenu_chk = QCheckBox("Add to Start Menu")
        self._sett_startmenu_chk.setChecked(windows_startup_mod.is_start_menu_enabled())
        self._sett_startmenu_chk.setToolTip(
            "Create (or remove) a Start Menu shortcut for this application.\n"
            "Works with both the .exe build and the Python script."
        )
        self._sett_startmenu_chk.stateChanged.connect(self._on_sett_start_menu)
        f.addWidget(self._sett_startmenu_chk)

        _startup_enabled = windows_startup_mod.is_startup_enabled()
        self._sett_startup_chk = QCheckBox("Start with Windows")
        self._sett_startup_chk.setChecked(_startup_enabled)
        self._sett_startup_chk.setToolTip(
            "Start Evanovar RAM automatically when you sign in to Windows.\n"
            "This creates a shortcut in your Windows Startup folder."
        )
        self._sett_startup_chk.stateChanged.connect(self._on_sett_startup)
        f.addWidget(self._sett_startup_chk)

        f.addWidget(_sec("RECENT GAMES"))
        mg_row = QHBoxLayout()
        mg_row.setContentsMargins(0, 0, 0, 0)
        mg_l = QLabel("Max Recent Games")
        mg_l.setToolTip(
            "How many recent games to keep in the history list.\n"
            "Older entries are dropped automatically."
        )
        mg_row.addWidget(mg_l)
        mg_row.addStretch(1)
        self._sett_mg_spin = QSpinBox()
        self._sett_mg_spin.setRange(5, 50)
        self._sett_mg_spin.setValue(actions.get_recent_games_limit(S))
        self._sett_mg_spin.setFixedWidth(64)
        self._sett_mg_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._sett_mg_spin.valueChanged.connect(
            self._on_sett_max_recent_games
        )
        mg_row.addWidget(self._sett_mg_spin)
        f.addLayout(mg_row)

        f.addStretch(1)

        # Roblox (Page 1)
        sa, f = _scrollable()
        sa.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content_stack.addWidget(sa)

        f.addWidget(_sec("LAUNCHER"))
        _launcher_lbl = QLabel(
            "Choose how Roblox is launched when you join a game."
        )
        theme_runtime.bind_style(_launcher_lbl, f'color: {theme_styles.MUTED}; font-size: 10px;')
        _launcher_lbl.setWordWrap(True)
        f.addWidget(_launcher_lbl)

        LAUNCHERS = [
            ("default",   "Automatic (roblox://)",
             "Launch via the standard roblox:// URI protocol (roblox-player)."),
            ("bloxstrap", "Bloxstrap",
             "Launch using Bloxstrap, an open-source Roblox bootstrapper with extra features."),
            ("fishstrap", "Fishstrap",
             "Launch using Fishstrap, a Bloxstrap fork."),
            ("froststrap", "Froststrap",
             "Launch using Froststrap."),
            ("client", "Roblox Client (direct .exe)",
             "Directly invoke the RobloxPlayerBeta.exe."),
            ("custom",    "Custom",
             "Specify a custom executable path to use as the launcher."),
        ]
        _cur_launcher = S.get("roblox_launcher", "default")
        _launcher_grp = QButtonGroup(sa)
        self._sett_launcher_radios: dict[str, QRadioButton] = {}

        for key, label, tip in LAUNCHERS:
            rb = QRadioButton(label)
            rb.setToolTip(tip)
            rb.setChecked(key == _cur_launcher)
            _launcher_grp.addButton(rb)
            self._sett_launcher_radios[key] = rb
            f.addWidget(rb)

        # Custom path row
        _custom_row = QHBoxLayout()
        _custom_row.setContentsMargins(20, 0, 0, 0)
        self._sett_custom_launcher_edit = QLineEdit()
        self._sett_custom_launcher_edit.setPlaceholderText("Path to launcher .exe ...")
        self._sett_custom_launcher_edit.setText(str(S.get("custom_roblox_launcher_path", "") or ""))
        self._sett_custom_launcher_edit.setEnabled(_cur_launcher == "custom")
        self._sett_custom_launcher_edit.editingFinished.connect(
            lambda: actions.save_ui_setting(
                "custom_roblox_launcher_path",
                self._sett_custom_launcher_edit.text(),
            )
        )
        _custom_row.addWidget(self._sett_custom_launcher_edit)
        _browse_btn = QPushButton("Browse")
        _browse_btn.setFixedWidth(60)
        _browse_btn.setEnabled(_cur_launcher == "custom")
        _browse_btn.clicked.connect(self._on_sett_browse_launcher)
        _custom_row.addWidget(_browse_btn)
        f.addLayout(_custom_row)
        self._sett_browse_btn = _browse_btn

        def _on_launcher_toggled(key):
            def _h(checked):
                if checked:
                    actions.save_ui_setting("roblox_launcher", key)
                    is_custom = (key == "custom")
                    self._sett_custom_launcher_edit.setEnabled(is_custom)
                    self._sett_browse_btn.setEnabled(is_custom)
            return _h

        for key, rb in self._sett_launcher_radios.items():
            rb.toggled.connect(_on_launcher_toggled(key))

        f.addWidget(_sec("WINDOWS"))
        self._sett_rename_chk = _chk(
            "rename_roblox_windows", "Rename Roblox to",
            "Set each Roblox window's title bar to the account username or saved note.",
            on_change=self._on_sett_rename_windows,
        )
        f.addWidget(self._sett_rename_chk)

        rename_mode_row = QHBoxLayout()
        rename_mode_row.setContentsMargins(20, 0, 0, 0)
        rename_mode_label = QLabel("Mode:")
        rename_mode_row.addWidget(rename_mode_label)
        self._sett_rename_mode_group = QButtonGroup(self)
        self._sett_rename_username_radio = QRadioButton("Username")
        self._sett_rename_note_radio = QRadioButton("Note")
        self._sett_rename_mode_group.addButton(self._sett_rename_username_radio)
        self._sett_rename_mode_group.addButton(self._sett_rename_note_radio)
        rename_mode = S.get("rename_roblox_windows_mode", "username")
        if rename_mode not in ("username", "note"):
            rename_mode = "username"
        self._sett_rename_username_radio.setChecked(rename_mode == "username")
        self._sett_rename_note_radio.setChecked(rename_mode == "note")
        self._sett_rename_username_radio.toggled.connect(
            lambda checked: self._on_sett_rename_mode("username", checked)
        )
        self._sett_rename_note_radio.toggled.connect(
            lambda checked: self._on_sett_rename_mode("note", checked)
        )
        rename_mode_row.addWidget(self._sett_rename_username_radio)
        rename_mode_row.addWidget(self._sett_rename_note_radio)
        rename_mode_row.addStretch(1)
        f.addLayout(rename_mode_row)
        self._update_rename_mode_controls()

        self._sett_monitoring_chk = _chk(
            "presence_indicator", "Account Activity Monitor",
            "Show online status and local Roblox RAM and CPU usage.\n"
            "Scans saved accounts every 5 seconds without using the Roblox API.",
            on_change=self._on_sett_presence_indicator,
        )
        f.addWidget(self._sett_monitoring_chk)

        # Start scanner immediately if the setting is already on
        if actions.load_ui_settings().get("presence_indicator", False):
            self._start_presence_scanner()

        f.addWidget(_sec("WINDOW GRID"))
        self._sett_window_grid_chk = _chk(
            "window_grid_enabled", "Enable Window Grid Keybind",
            "Register a global keybind that arranges every visible Roblox window\n"
            "into an equal grid on the monitor under your cursor.",
            on_change=self._on_sett_window_grid,
        )
        f.addWidget(self._sett_window_grid_chk)

        window_grid_row = QHBoxLayout()
        window_grid_row.setContentsMargins(20, 0, 0, 0)
        window_grid_label = QLabel("Keybind")
        window_grid_label.setToolTip(
            "Click the button, press a shortcut, then release its main key."
        )
        window_grid_row.addWidget(window_grid_label)
        window_grid_row.addStretch(1)
        self._sett_window_grid_key_btn = _HotkeyCaptureButton(
            str(
                S.get(
                    "window_grid_keybind",
                    window_grid_mod.DEFAULT_HOTKEY,
                )
                or window_grid_mod.DEFAULT_HOTKEY
            )
        )
        self._sett_window_grid_key_btn.setFixedWidth(150)
        self._sett_window_grid_key_btn.setEnabled(
            bool(S.get("window_grid_enabled", False))
        )
        self._sett_window_grid_key_btn.setToolTip(
            "Click to record a global keybind. Press Escape to cancel.\n"
            f"Default: {window_grid_mod.DEFAULT_HOTKEY}"
        )
        self._sett_window_grid_key_btn.recording_started.connect(
            self._unregister_window_grid_hotkey
        )
        self._sett_window_grid_key_btn.recording_canceled.connect(
            self._restore_window_grid_hotkey_after_recording
        )
        self._sett_window_grid_key_btn.sequence_changed.connect(
            self._on_sett_window_grid_keybind
        )
        window_grid_row.addWidget(self._sett_window_grid_key_btn)
        f.addLayout(window_grid_row)

        f.addWidget(_sec("FIXES"))
        self._sett_installer_fix_chk = _chk(
            "roblox_installer_fix", "Roblox Installer Fix",
            "Moves RobloxPlayerInstaller.exe out of each Roblox version folder\n"
            "on launch to stop the installer popup, then restores it on exit.",
            on_change=self._on_sett_installer_fix,
        )
        f.addWidget(self._sett_installer_fix_chk)

        f.addWidget(_sec("RAM OPTIMIZATION"))
        self._sett_boost_ram_chk = _chk(
            "optimize_roblox_ram", "Boost Roblox RAM Limit (May Cause Crash)",
            "Periodically trim Roblox working-set memory to reduce RAM usage.\n"
            "May causes crash when using this feature, use with caution.",
            on_change=self._on_sett_boost_ram,
        )
        f.addWidget(self._sett_boost_ram_chk)

        ram_row = QHBoxLayout()
        ram_row.setContentsMargins(20, 0, 0, 0)
        _ram_lbl = QLabel("Low RAM Limit (MB)")
        _ram_lbl.setToolTip(
            "Target memory limit per Roblox process in megabytes.\n"
            "Processes using more than this will have their working set trimmed."
        )
        ram_row.addWidget(_ram_lbl)
        ram_row.addStretch(1)
        self._sett_ram_spin = QSpinBox()
        self._sett_ram_spin.setRange(100, 8192)
        self._sett_ram_spin.setValue(int(S.get("optimize_roblox_ram_limit_mb", 750)))
        self._sett_ram_spin.setSuffix(" MB")
        self._sett_ram_spin.setFixedWidth(90)
        self._sett_ram_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._sett_ram_spin.setEnabled(S.get("optimize_roblox_ram", False))
        self._sett_ram_spin.valueChanged.connect(
            lambda v: actions.save_ui_setting("optimize_roblox_ram_limit_mb", v)
        )
        ram_row.addWidget(self._sett_ram_spin)
        f.addLayout(ram_row)

        f.addWidget(_sec("ROBLOX DOWNLOADER"))
        _roblox_downloader_desc = QLabel(
            "Download a Windows Roblox Player deployment directly from Roblox."
        )
        theme_runtime.bind_style(_roblox_downloader_desc, f'color: {theme_styles.MUTED}; font-size: 10px;')
        _roblox_downloader_desc.setWordWrap(True)
        f.addWidget(_roblox_downloader_desc)

        _roblox_downloader_custom = bool(
            S.get("roblox_downloader_customizations", False)
        )
        self._sett_roblox_downloader_custom_chk = _chk(
            "roblox_downloader_customizations",
            "Enable Customizations",
            "Enable a custom Roblox version hash and download location.\n"
            "When disabled, the latest LIVE version is downloaded to Roblox's "
            "default Versions folder.",
            on_change=self._on_sett_roblox_downloader_customizations,
        )
        f.addWidget(self._sett_roblox_downloader_custom_chk)

        roblox_version_row = QHBoxLayout()
        roblox_version_row.setContentsMargins(20, 0, 0, 0)
        roblox_version_label = QLabel("Version")
        roblox_version_label.setFixedWidth(78)
        roblox_version_label.setToolTip(
            "Use LIVE for the latest WindowsPlayer version,\n"
            "or enter a specific version hash."
        )
        roblox_version_row.addWidget(roblox_version_label)
        self._sett_roblox_downloader_version_edit = QLineEdit()
        self._sett_roblox_downloader_version_edit.setPlaceholderText("LIVE")
        self._sett_roblox_downloader_version_edit.setText(
            str(S.get("roblox_downloader_version", "LIVE") or "LIVE")
        )
        self._sett_roblox_downloader_version_edit.setEnabled(
            _roblox_downloader_custom
        )
        self._sett_roblox_downloader_version_edit.editingFinished.connect(
            lambda: actions.save_ui_setting(
                "roblox_downloader_version",
                self._sett_roblox_downloader_version_edit.text(),
            )
        )
        roblox_version_row.addWidget(self._sett_roblox_downloader_version_edit, 1)
        f.addLayout(roblox_version_row)

        roblox_location_row = QHBoxLayout()
        roblox_location_row.setContentsMargins(20, 0, 0, 0)
        roblox_location_label = QLabel("Location Path")
        roblox_location_label.setFixedWidth(78)
        roblox_location_label.setToolTip(
            "Folder that will contain the downloaded version folder."
        )
        roblox_location_row.addWidget(roblox_location_label)
        self._sett_roblox_downloader_location_edit = QLineEdit()
        self._sett_roblox_downloader_location_edit.setPlaceholderText(
            roblox_downloader_mod.get_default_versions_path()
        )
        self._sett_roblox_downloader_location_edit.setText(
            str(
                S.get(
                    "roblox_downloader_location",
                    roblox_downloader_mod.get_default_versions_path(),
                )
                or roblox_downloader_mod.get_default_versions_path()
            )
        )
        self._sett_roblox_downloader_location_edit.setEnabled(
            _roblox_downloader_custom
        )
        self._sett_roblox_downloader_location_edit.editingFinished.connect(
            lambda: actions.save_ui_setting(
                "roblox_downloader_location",
                self._sett_roblox_downloader_location_edit.text(),
            )
        )
        roblox_location_row.addWidget(
            self._sett_roblox_downloader_location_edit,
            1,
        )
        self._sett_roblox_downloader_browse_btn = QPushButton("Browse Folder")
        self._sett_roblox_downloader_browse_btn.setEnabled(
            _roblox_downloader_custom
        )
        self._sett_roblox_downloader_browse_btn.clicked.connect(
            self._on_sett_browse_roblox_download_path
        )
        roblox_location_row.addWidget(self._sett_roblox_downloader_browse_btn)
        f.addLayout(roblox_location_row)

        self._sett_roblox_downloader_btn = QPushButton("Download Latest Roblox")
        self._sett_roblox_downloader_btn.setToolTip(
            "Download and extract the selected WindowsPlayer deployment."
        )
        theme_runtime.bind_style(self._sett_roblox_downloader_btn, f"""
            QPushButton {{ background: {theme_styles.INPUT}; color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; border-radius: 0; text-align: center; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            """)
        self._sett_roblox_downloader_btn.clicked.connect(
            self._on_sett_download_roblox
        )
        f.addWidget(self._sett_roblox_downloader_btn)

        f.addWidget(_sec("ROBLOX SETTINGS"))
        self._roblox_settings_config = roblox_settings_mod.get_customization_config(
            settings=S
        )
        self._roblox_settings_pending_config = dict(self._roblox_settings_config)

        _roblox_settings_desc = QLabel(
            "Close Roblox before applying changes so it does not overwrite them."
        )
        theme_runtime.bind_style(_roblox_settings_desc, f'color: {theme_styles.MUTED}; font-size: 10px;')
        _roblox_settings_desc.setWordWrap(True)
        f.addWidget(_roblox_settings_desc)

        f.addLayout(self._build_roblox_settings_path_row())

        self._roblox_settings_search = QLineEdit()
        self._roblox_settings_search.setPlaceholderText("Search Roblox settings...")
        self._roblox_settings_search.textChanged.connect(
            self._filter_roblox_settings
        )
        f.addWidget(self._roblox_settings_search)

        self._roblox_settings_tree = QTreeWidget()
        self._roblox_settings_tree.setColumnCount(3)
        self._roblox_settings_tree.setHeaderLabels(["Setting", "Type", "Value"])
        self._roblox_settings_tree.setFixedHeight(200)
        self._roblox_settings_tree.setRootIsDecorated(False)
        self._roblox_settings_tree.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._roblox_settings_tree.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._roblox_settings_tree.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._roblox_settings_tree.header().setStretchLastSection(True)
        self._roblox_settings_tree.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self._roblox_settings_tree.header().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents
        )
        self._roblox_settings_tree.itemSelectionChanged.connect(
            self._on_roblox_setting_selected
        )
        f.addWidget(self._roblox_settings_tree)

        _selected_row = QHBoxLayout()
        _selected_row.setContentsMargins(20, 0, 0, 0)
        _selected_row.addWidget(QLabel("Selected Setting"))
        self._roblox_settings_selected_label = QLabel("None")
        theme_runtime.bind_style(self._roblox_settings_selected_label, f'color: {theme_styles.MUTED};')
        _selected_row.addWidget(self._roblox_settings_selected_label, 1)
        f.addLayout(_selected_row)

        _type_row = QHBoxLayout()
        _type_row.setContentsMargins(20, 0, 0, 0)
        _type_row.addWidget(QLabel("Type"))
        self._roblox_settings_type_label = QLabel("None")
        theme_runtime.bind_style(self._roblox_settings_type_label, f'color: {theme_styles.MUTED};')
        _type_row.addWidget(self._roblox_settings_type_label, 1)
        f.addLayout(_type_row)

        _state_row = QHBoxLayout()
        _state_row.setContentsMargins(20, 0, 0, 0)
        _state_row.addWidget(QLabel("State"))
        self._roblox_settings_state_label = QLabel("Ready")
        theme_runtime.bind_style(self._roblox_settings_state_label, f'color: {theme_styles.MUTED};')
        _state_row.addWidget(self._roblox_settings_state_label, 1)
        f.addLayout(_state_row)

        _value_row = QHBoxLayout()
        _value_row.setContentsMargins(20, 0, 0, 0)
        _value_row.addWidget(QLabel("Value"))
        self._roblox_settings_value_stack = QStackedWidget()
        self._roblox_settings_value_edit = QLineEdit()
        self._roblox_settings_value_edit.editingFinished.connect(
            self._on_roblox_setting_text_finished
        )
        self._roblox_settings_value_stack.addWidget(
            self._roblox_settings_value_edit
        )
        self._roblox_settings_bool_edit = QCheckBox("false")
        self._roblox_settings_bool_edit.stateChanged.connect(
            self._on_roblox_setting_bool_changed
        )
        self._roblox_settings_value_stack.addWidget(
            self._roblox_settings_bool_edit
        )
        self._roblox_settings_value_stack.setEnabled(False)
        _value_row.addWidget(self._roblox_settings_value_stack, 1)
        f.addLayout(_value_row)

        _roblox_settings_btn_row = QHBoxLayout()
        _roblox_settings_btn_row.setContentsMargins(20, 0, 0, 0)
        self._roblox_settings_reload_btn = QPushButton("Reload from Roblox")
        self._roblox_settings_reload_btn.clicked.connect(
            self._reload_roblox_settings
        )
        self._roblox_settings_apply_btn = QPushButton("Apply to Roblox")
        self._roblox_settings_apply_btn.setEnabled(False)
        self._roblox_settings_apply_btn.clicked.connect(
            self._apply_roblox_settings
        )
        _roblox_settings_btn_row.addWidget(self._roblox_settings_reload_btn)
        _roblox_settings_btn_row.addStretch(1)
        _roblox_settings_btn_row.addWidget(self._roblox_settings_apply_btn)
        f.addLayout(_roblox_settings_btn_row)

        self._roblox_settings_auto_apply_chk = QCheckBox(
            "Auto Apply Settings"
        )
        self._roblox_settings_auto_apply_chk.setChecked(
            bool(self._roblox_settings_config.get("auto_apply", False))
        )
        self._roblox_settings_auto_apply_chk.stateChanged.connect(
            self._on_roblox_advanced_auto_apply_toggle
        )
        f.addWidget(self._roblox_settings_auto_apply_chk)

        f.addStretch(1)


        # Themes
        self._theme_editor = ThemeEditor(theme_runtime.get_manager(), self)
        content_stack.addWidget(self._theme_editor)

        # Misc (Page 4)
        sa, f = _scrollable()
        content_stack.addWidget(sa)

        f.addWidget(_sec("BROWSER ENGINE"))
        _br_lbl = QLabel(
            "Supported browsers: Chrome, Firefox, Edge, and built-in Chromium. "
            "Brave and Opera GX users should select Chromium."
        )
        theme_runtime.bind_style(_br_lbl, f'color: {theme_styles.MUTED}; font-size: 10px;')
        _br_lbl.setWordWrap(True)
        f.addWidget(_br_lbl)

        _cur_br = S.get("browser_type", "chrome")
        _br_grp = QButtonGroup(sa)
        for br_key, br_label, br_tip in [
            ("chrome", "Google Chrome",
             "Use Google Chrome through Selenium. Google Chrome must be installed."),
            ("firefox", "Mozilla Firefox",
             "Use Mozilla Firefox through Selenium. Mozilla Firefox must be installed."),
            ("edge", "Microsoft Edge",
             "Use Microsoft Edge through Selenium. Microsoft Edge must be installed."),
            ("chromium", "Chromium",
             "Use the built-in Chromium and matching driver. Download it with the button below."),
        ]:
            rb = QRadioButton(br_label)
            rb.setChecked(br_key == _cur_br)
            rb.setToolTip(br_tip)
            _br_grp.addButton(rb)
            rb.toggled.connect(
                (lambda k: lambda checked: actions.save_ui_setting("browser_type", k) if checked else None)(br_key)
            )
            f.addWidget(rb)

        _chromium_installed = bool(chromium_mod.validate_chromium())
        self._sett_chromium_btn = QPushButton(
            "Reinstall Chromium" if _chromium_installed else "Download Chromium"
        )
        self._sett_chromium_btn.setEnabled(True)
        self._sett_chromium_btn.setToolTip(
            "Download the latest portable Chromium and matching ChromeDriver.\n"
            "Reinstalling replaces the current Chromium folder with a clean copy."
        )
        self._sett_chromium_btn.clicked.connect(self._on_sett_dl_chromium)
        f.addLayout(_sub_indent(self._sett_chromium_btn))
        if self._chromium_status_result is not None:
            self._on_chromium_status(self._chromium_status_result)

        f.addWidget(_sec("ENCRYPTION"))
        _enc_btn = QPushButton("Switch Encryption Method")
        _enc_btn.setToolTip(
            "Change between hardware-based and password-based encryption.\n"
            "You will need to re-import your accounts after switching."
        )
        _enc_btn.clicked.connect(self._on_sett_switch_encryption)
        f.addWidget(_enc_btn)

        f.addWidget(_sec("DATA"))
        f.addWidget(QLabel("Data Folder"))
        current_folder = QLineEdit(os.path.normpath(get_data_dir()))
        current_folder.setReadOnly(True)
        current_folder.setAccessibleName("Data Folder")
        f.addWidget(current_folder)

        folder_row = QHBoxLayout()
        choose_folder = QPushButton("Choose Folder")
        choose_folder.clicked.connect(self._on_choose_data_folder)
        folder_row.addWidget(choose_folder)
        reset_folder = QPushButton("Use LocalAppData")
        reset_folder.setEnabled(
            os.path.normcase(os.path.normpath(get_data_dir()))
            != os.path.normcase(os.path.normpath(get_default_data_dir()))
            or get_preferred_data_dir() != get_default_data_dir()
        )
        reset_folder.clicked.connect(lambda: self._switch_data_folder(None))
        folder_row.addWidget(reset_folder)
        f.addLayout(folder_row)

        _export_btn = QPushButton("Export Accounts")
        _export_btn.setToolTip(
            "Save all accounts to a file protected by a password you choose.\n"
            "Use it to back up your accounts or to move them to another computer."
        )
        _export_btn.clicked.connect(self._on_sett_export_accounts)
        f.addWidget(_export_btn)

        _import_btn = QPushButton("Import Accounts")
        _import_btn.setToolTip(
            "Add the accounts from a file made with Export Accounts.\n"
            "You can choose whether accounts that already exist are replaced."
        )
        _import_btn.clicked.connect(self._on_sett_import_accounts)
        f.addWidget(_import_btn)

        _wipe_btn = QPushButton("Wipe All Data")
        _wipe_btn.setToolTip(
            "Permanently delete all saved accounts, settings, and cached data.\n"
            "This action cannot be undone."
        )
        theme_runtime.bind_style(_wipe_btn, """
            QPushButton { color: @RAM_ERROR@; border-color: @RAM_DANGER_SURFACE@; }
            QPushButton:hover { background: @RAM_DANGER_SURFACE@; color: @RAM_ERROR@; }
            """)
        _wipe_btn.clicked.connect(self._on_sett_wipe_data)
        f.addWidget(_wipe_btn)

        f.addStretch(1)

        # Developer (Page 5)
        sa, f = _scrollable()
        content_stack.addWidget(sa)

        f.addWidget(_sec("DEVELOPER"))
        self._sett_devmode_chk = _chk(
            "developer_mode", "Developer Mode",
            "Unlock developer-only features.\n"
            "Enables Copy Cookie and WebSocket controls.",
            on_change=self._on_sett_developer_mode,
        )
        f.addWidget(self._sett_devmode_chk)

        self._sett_copycookie_chk = _chk(
            "enable_copy_cookie", "Enable Copy Cookie Button",
            "Show a Copy Cookie button on each account entry.\n"
            "WARNING: cookies grant full account access, never share them.",
        )
        f.addWidget(self._sett_copycookie_chk)
        _dev_on = S.get("developer_mode", False)
        self._sett_copycookie_chk.setEnabled(_dev_on)

        f.addWidget(_sec("WEBSOCKET SERVER"))
        self._sett_ws_chk = _chk(
            "websocket_enabled", "Enable WebSocket Server",
            "Start a local WebSocket server so external scripts can\n"
            "query account data and trigger actions.",
            on_change=self._on_sett_ws_changed,
        )
        f.addWidget(self._sett_ws_chk)
        self._sett_ws_chk.setEnabled(_dev_on)

        ws_port_row = QHBoxLayout()
        ws_port_row.setContentsMargins(20, 0, 0, 0)
        _wsp_lbl = QLabel("Port")
        _wsp_lbl.setToolTip("TCP port for the WebSocket server (default: 7963).")
        ws_port_row.addWidget(_wsp_lbl)
        ws_port_row.addStretch(1)
        self._sett_ws_port = QSpinBox()
        self._sett_ws_port.setRange(1024, 65535)
        self._sett_ws_port.setValue(int(S.get("websocket_port", 7963)))
        self._sett_ws_port.setFixedWidth(80)
        self._sett_ws_port.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._sett_ws_port.valueChanged.connect(
            lambda v: actions.save_ui_setting("websocket_port", v)
        )
        ws_port_row.addWidget(self._sett_ws_port)
        f.addLayout(ws_port_row)

        self._sett_ws_pw_chk = _chk(
            "websocket_require_password", "Require Password",
            "Clients must supply a password to connect to the WebSocket server.",
            on_change=self._on_sett_ws_password_required,
        )
        f.addLayout(_sub_indent(self._sett_ws_pw_chk))

        self._sett_ws_saved_password = str(
            self.manager.get_secure_setting("websocket_password", "") or ""
        )
        ws_password_row = QHBoxLayout()
        ws_password_row.setContentsMargins(20, 0, 0, 0)
        ws_password_label = QLabel("Password")
        ws_password_row.addWidget(ws_password_label)
        ws_password_row.addStretch(1)
        self._sett_ws_password_edit = QLineEdit()
        self._sett_ws_password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._sett_ws_password_edit.setMaxLength(256)
        self._sett_ws_password_edit.setFixedWidth(180)
        self._sett_ws_password_edit.setText(self._sett_ws_saved_password)
        self._sett_ws_password_edit.setToolTip(
            "Password used by AUTH <password> | <command>."
        )
        ws_password_row.addWidget(self._sett_ws_password_edit)
        self._sett_ws_password_set_btn = QPushButton("Set")
        self._sett_ws_password_set_btn.setFixedWidth(60)
        self._sett_ws_password_set_btn.clicked.connect(
            self._on_sett_ws_password_save
        )
        ws_password_row.addWidget(self._sett_ws_password_set_btn)
        f.addLayout(ws_password_row)

        self._update_ws_password_controls()

        ws_docs_btn = QPushButton("Read Documentation")
        ws_docs_btn.clicked.connect(
            lambda: webbrowser.open("https://www.evanovarram.com/documentation/developer")
        )
        f.addWidget(ws_docs_btn)

        f.addStretch(1)

        # Donations (Page 6)
        content_stack.addWidget(self._build_donations_panel())

        return panel

    def _on_sett_topmost(self, enabled: bool):
        current = bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        if current == enabled:
            return
        restore_window_grid = self._window_grid_hotkey_registered
        if restore_window_grid:
            self._unregister_window_grid_hotkey()
        self.hide()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
        self.show()
        for detached in self._detached_windows.values():
            was_visible = detached.isVisible()
            was_maximized = detached.isMaximized()
            was_minimized = detached.isMinimized()
            detached.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
            if not was_visible:
                continue
            if was_maximized:
                detached.showMaximized()
            elif was_minimized:
                detached.showMinimized()
            else:
                detached.showNormal()
        if restore_window_grid:
            QTimer.singleShot(
                0,
                lambda: self._apply_window_grid_hotkey(show_error=False),
            )
        print(f"[INFO] Always on Top {'enabled' if enabled else 'disabled'}")

    def _on_sett_multi_select(self, enabled: bool):
        if hasattr(self, "_account_list") and self._account_list:
            mode = (QAbstractItemView.SelectionMode.ExtendedSelection
                    if enabled else
                    QAbstractItemView.SelectionMode.SingleSelection)
            self._account_list.setSelectionMode(mode)

    def _on_sett_start_menu(self, state: int) -> None:
        enabled = state == Qt.CheckState.Checked.value
        self._run_shortcut_toggle(
            "start_menu", enabled, self._sett_startmenu_chk,
            windows_startup_mod.enable_start_menu if enabled else windows_startup_mod.disable_start_menu,
        )

    def _run_shortcut_toggle(self, kind: str, enabled: bool, checkbox: QCheckBox, work) -> None:
        checkbox.setEnabled(False)

        def _worker() -> None:
            self._bridge.shortcut_toggle_done.emit(kind, enabled, work())

        threading.Thread(target=_worker, daemon=True, name=f"shortcut-{kind}").start()

    def _on_shortcut_toggle_done(self, kind: str, enabled: bool, result) -> None:
        startup = kind == "startup"
        checkbox = self._sett_startup_chk if startup else self._sett_startmenu_chk
        checkbox.setEnabled(True)
        if result:
            if startup:
                actions.save_ui_setting("start_with_windows", enabled)
                print(f"[INFO] Start with Windows {'enabled' if enabled else 'disabled'}")
            else:
                print(f"[INFO] Start Menu shortcut {'created' if enabled else 'removed'}")
            return

        checkbox.blockSignals(True)
        checkbox.setChecked(not enabled)
        checkbox.blockSignals(False)
        if startup:
            actions.save_ui_setting("start_with_windows", not enabled)
        self._show_operation_error(result)

    def _on_sett_startup(self, state: int) -> None:
        enabled = state == Qt.CheckState.Checked.value
        self._run_shortcut_toggle(
            "startup", enabled, self._sett_startup_chk,
            windows_startup_mod.enable_startup if enabled else windows_startup_mod.disable_startup,
        )

    def _on_sett_boost_ram(self, enabled: bool):
        if hasattr(self, "_sett_ram_spin"):
            self._sett_ram_spin.setEnabled(enabled)
        if enabled:
            self._start_ram_boost()
        else:
            self._stop_ram_boost()

    def _on_sett_rename_windows(self, enabled: bool):
        self._update_rename_mode_controls()
        if enabled:
            self._start_rename_windows()
        else:
            self._stop_rename_windows()

    def _update_rename_mode_controls(self):
        if not hasattr(self, "_sett_rename_chk"):
            return
        enabled = self._sett_rename_chk.isChecked()
        self._sett_rename_username_radio.setEnabled(enabled)
        self._sett_rename_note_radio.setEnabled(enabled)

    def _on_sett_rename_mode(self, mode: str, checked: bool):
        if not checked:
            return
        if mode not in ("username", "note"):
            mode = "username"
        actions.save_ui_setting("rename_roblox_windows_mode", mode)
        if self._window_renamer is not None:
            self._window_renamer.set_title_mode(mode)

    def _on_sett_presence_indicator(self, enabled: bool):
        if enabled:
            self._start_presence_scanner()
        else:
            self._stop_presence_scanner()
        self._refresh_account_list()

    def _on_sett_installer_fix(self, enabled: bool):
        try:
            if enabled:
                RobloxAPI.quarantine_installers()
            else:
                RobloxAPI.restore_installers()
        except Exception as e:
            print(f"[ERROR] Roblox Installer Fix toggle failed: {e}")

    def _build_roblox_settings_path_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(20, 0, 0, 0)
        label = QLabel("Path")
        label.setFixedWidth(78)
        label.setToolTip(
            "Defaults to Roblox's GlobalBasicSettings_13.xml in Local AppData.\n"
            "Browse for a custom Roblox settings XML file."
        )
        row.addWidget(label)
        self._roblox_settings_path_edit = QLineEdit()
        self._roblox_settings_path_edit.setReadOnly(True)
        self._roblox_settings_path_edit.setMinimumWidth(0)
        self._roblox_settings_path_edit.setAccessibleName("Roblox settings XML location")
        self._roblox_settings_path_edit.setPlaceholderText("Default Roblox settings location")
        label.setBuddy(self._roblox_settings_path_edit)
        row.addWidget(self._roblox_settings_path_edit, 1)
        self._roblox_settings_browse_btn = QPushButton("Browse File")
        self._roblox_settings_browse_btn.clicked.connect(self._browse_roblox_settings_path)
        row.addWidget(self._roblox_settings_browse_btn)
        self._refresh_roblox_settings_path()
        return row

    def _refresh_roblox_settings_path(self):
        path = roblox_settings_mod.get_settings_path()
        text = str(path) if path is not None else ""
        self._roblox_settings_path_edit.setText(text)
        self._roblox_settings_path_edit.setToolTip(text)
        self._update_roblox_settings_path_controls()

    def _update_roblox_settings_path_controls(self):
        if not hasattr(self, "_roblox_settings_browse_btn"):
            return
        busy = any((
            self._roblox_settings_loading,
            self._roblox_settings_applying,
            self._roblox_settings_auto_applying,
            self._roblox_settings_path_changing,
        ))
        self._roblox_settings_browse_btn.setEnabled(not busy)

    def _browse_roblox_settings_path(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Roblox Settings XML", self._roblox_settings_path_edit.text(),
            "XML files (*.xml);;All files (*)",
        )
        if path:
            self._set_roblox_settings_path(path)

    def _set_roblox_settings_path(self, path: str):
        if any((
            self._roblox_settings_loading, self._roblox_settings_applying,
            self._roblox_settings_auto_applying, self._roblox_settings_path_changing,
        )):
            return
        self._roblox_settings_path_changing = True
        self._roblox_settings_reload_btn.setEnabled(False)
        self._roblox_settings_apply_btn.setEnabled(False)
        self._roblox_settings_auto_apply_chk.setEnabled(False)
        self._roblox_settings_value_stack.setEnabled(False)
        self._roblox_settings_state_label.setText("Loading location...")
        self._update_roblox_settings_path_controls()
        roblox_settings_mod.set_settings_path_async(
            path, self._bridge.roblox_settings_path_changed.emit,
        )

    def _on_roblox_settings_path_changed(self, result: OperationResult):
        self._roblox_settings_path_changing = False
        self._refresh_roblox_settings_path()
        if result and bool((result.data or {}).get("changed", False)):
            self._load_roblox_settings(show_error=True)
            return
        self._roblox_settings_reload_btn.setEnabled(True)
        self._roblox_settings_auto_apply_chk.setEnabled(bool(self._roblox_settings_records))
        self._update_roblox_settings_apply_state()
        self._on_roblox_setting_selected()
        if not result:
            self._show_operation_error(result)

    def _load_roblox_settings(
        self,
        show_error: bool = True,
        reload_from_roblox: bool = False,
    ):
        if self._roblox_settings_loading or self._roblox_settings_applying:
            return
        self._roblox_settings_loading = True
        self._update_roblox_settings_path_controls()
        self._roblox_settings_show_load_error = show_error
        self._roblox_settings_reload_btn.setEnabled(False)
        self._roblox_settings_apply_btn.setEnabled(False)
        self._roblox_settings_auto_apply_chk.setEnabled(False)
        if reload_from_roblox:
            roblox_settings_mod.reload_local_profile_from_roblox_async(
                self._bridge.roblox_settings_loaded.emit
            )
        else:
            roblox_settings_mod.load_local_profile_async(
                self._bridge.roblox_settings_loaded.emit
            )

    def _on_roblox_settings_loaded(self, result: OperationResult):
        self._roblox_settings_loading = False
        self._update_roblox_settings_path_controls()
        self._roblox_settings_reload_btn.setEnabled(True)
        if not result:
            self._roblox_settings_records.clear()
            self._roblox_settings_pending.clear()
            self._roblox_settings_file_hash = ""
            self._roblox_settings_tree.clear()
            self._roblox_settings_selected_label.setText("None")
            self._roblox_settings_type_label.setText("None")
            self._roblox_settings_value_stack.setEnabled(False)
            self._roblox_settings_auto_apply_chk.setEnabled(False)
            self._roblox_settings_startup_reload = False
            self._update_roblox_settings_apply_state()
            if self._roblox_settings_show_load_error:
                self._show_operation_error(result)
            return

        data = result.data or {}
        self._roblox_settings_file_hash = str(data.get("file_hash", ""))
        self._roblox_settings_records = {
            str(record["key"]): dict(record)
            for record in data.get("settings", [])
        }
        self._roblox_settings_pending.clear()
        self._roblox_settings_config = roblox_settings_mod.get_customization_config(
            settings=actions.load_ui_settings(),
            records=self._roblox_settings_records,
        )
        self._roblox_settings_pending_config = dict(self._roblox_settings_config)
        self._populate_roblox_settings_tree()
        self._roblox_settings_auto_apply_chk.blockSignals(True)
        self._roblox_settings_auto_apply_chk.setEnabled(True)
        self._roblox_settings_auto_apply_chk.setChecked(
            bool(self._roblox_settings_config.get("auto_apply", False))
        )
        self._roblox_settings_auto_apply_chk.blockSignals(False)
        self._update_roblox_settings_apply_state()
        if self._roblox_settings_startup_reload:
            self._roblox_settings_startup_reload = False
            if (
                bool(self._roblox_settings_config.get("auto_apply", False))
                or bool(self._roblox_settings_config.get("lock_owned", False))
            ):
                QTimer.singleShot(0, self._start_roblox_auto_apply)

    def _populate_roblox_settings_tree(self):
        selected_key = self._current_roblox_setting_key()
        self._roblox_settings_tree.clear()
        search_text = self._roblox_settings_search.text().strip().lower()
        selected_item = None
        for key, record in sorted(
            self._roblox_settings_records.items(),
            key=lambda item: item[1].get("name", item[0]).lower(),
        ):
            value = str(record.get("value", ""))
            searchable = " ".join((
                key,
                str(record.get("name", "")),
                str(record.get("xml_type", "")),
                value,
            )).lower()
            if search_text and search_text not in searchable:
                continue
            setting_name = str(record.get("name", key))
            if bool(record.get("pending", False)):
                setting_name = f"{setting_name} *"
            item = QTreeWidgetItem([
                setting_name,
                str(record.get("xml_type", "")),
                value,
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, key)
            self._roblox_settings_tree.addTopLevelItem(item)
            if key == selected_key:
                selected_item = item

        if self._roblox_settings_tree.topLevelItemCount() == 0:
            empty_item = QTreeWidgetItem(["No settings found", "", ""])
            empty_item.setFlags(
                empty_item.flags() & ~Qt.ItemFlag.ItemIsEnabled
            )
            self._roblox_settings_tree.addTopLevelItem(empty_item)
            self._on_roblox_setting_selected()
        elif selected_item is not None:
            self._roblox_settings_tree.setCurrentItem(selected_item)
        else:
            self._roblox_settings_tree.setCurrentItem(
                self._roblox_settings_tree.topLevelItem(0)
            )

    def _filter_roblox_settings(self, _text: str):
        self._populate_roblox_settings_tree()

    def _current_roblox_setting_key(self) -> str:
        item = self._roblox_settings_tree.currentItem()
        if item is None:
            return ""
        return str(item.data(0, Qt.ItemDataRole.UserRole) or "")

    def _on_roblox_setting_selected(self):
        key = self._current_roblox_setting_key()
        record = self._roblox_settings_records.get(key)
        if record is None:
            self._roblox_settings_selected_label.setText("None")
            self._roblox_settings_type_label.setText("None")
            self._roblox_settings_state_label.setText("Ready")
            self._roblox_settings_value_stack.setEnabled(False)
            return

        value = str(record.get("value", ""))
        xml_type = str(record.get("xml_type", "string"))
        self._roblox_settings_editor_active = True
        self._roblox_settings_value_stack.setEnabled(
            bool(record.get("editable", True))
        )
        self._roblox_settings_selected_label.setText(key)
        self._roblox_settings_type_label.setText(xml_type)
        if bool(record.get("pending", False)):
            self._roblox_settings_state_label.setText("Pending")
        else:
            self._roblox_settings_state_label.setText("Ready")
        if xml_type == "bool":
            self._roblox_settings_value_stack.setCurrentIndex(1)
            checked = value.strip().lower() == "true"
            self._roblox_settings_bool_edit.setChecked(checked)
            self._roblox_settings_bool_edit.setText("true" if checked else "false")
        else:
            self._roblox_settings_value_stack.setCurrentIndex(0)
            self._roblox_settings_value_edit.setText(value)
        self._roblox_settings_editor_active = False

    def _on_roblox_setting_text_finished(self):
        if not self._roblox_settings_editor_active:
            self._stage_roblox_setting_value(
                self._roblox_settings_value_edit.text()
            )

    def _on_roblox_setting_bool_changed(self, state: int):
        checked = state == Qt.CheckState.Checked.value
        self._roblox_settings_bool_edit.setText("true" if checked else "false")
        if not self._roblox_settings_editor_active:
            self._stage_roblox_setting_value("true" if checked else "false")

    def _stage_roblox_setting_value(self, value: str):
        if self._roblox_settings_path_changing or self._roblox_settings_loading:
            return
        key = self._current_roblox_setting_key()
        record = self._roblox_settings_records.get(key)
        if record is None or not bool(record.get("editable", True)):
            return
        save_result = roblox_settings_mod.save_advanced_setting(key, str(value))
        if not save_result:
            self._roblox_settings_editor_active = True
            if str(record.get("xml_type", "string")) == "bool":
                checked = str(record.get("value", "")).lower() == "true"
                self._roblox_settings_bool_edit.setChecked(checked)
                self._roblox_settings_bool_edit.setText(
                    "true" if checked else "false"
                )
            else:
                self._roblox_settings_value_edit.setText(
                    str(record.get("value", ""))
                )
            self._roblox_settings_editor_active = False
            self._show_operation_error(save_result)
            return
        normalized = str((save_result.data or {}).get("settings", {}).get(key, {}).get("value", value))
        record["value"] = normalized
        record["pending"] = normalized != str(record.get("source_value", ""))
        self._roblox_settings_config = roblox_settings_mod.get_customization_config(
            records=self._roblox_settings_records
        )
        self._roblox_settings_pending_config = dict(self._roblox_settings_config)
        self._refresh_roblox_setting_row(key)
        self._update_roblox_settings_apply_state()
        self._on_roblox_setting_selected()

    def _refresh_roblox_setting_row(self, key: str):
        for index in range(self._roblox_settings_tree.topLevelItemCount()):
            item = self._roblox_settings_tree.topLevelItem(index)
            if item.data(0, Qt.ItemDataRole.UserRole) == key:
                record = self._roblox_settings_records.get(key, {})
                setting_name = str(record.get("name", key))
                if bool(record.get("pending", False)):
                    setting_name = f"{setting_name} *"
                item.setText(
                    2,
                    str(record.get("value", "")),
                )
                item.setText(
                    0,
                    setting_name,
                )
                break

    def _update_roblox_settings_apply_state(self):
        enabled = any(
            bool(record.get("pending", False))
            for record in self._roblox_settings_records.values()
        )
        self._roblox_settings_apply_btn.setEnabled(
            enabled
            and bool(self._roblox_settings_records)
            and not self._roblox_settings_loading
            and not self._roblox_settings_applying
            and not self._roblox_settings_path_changing
            and not self._roblox_settings_auto_applying
        )


    def _reload_roblox_settings(self):
        self._load_roblox_settings(
            show_error=True,
            reload_from_roblox=True,
        )

    def _apply_roblox_settings(self):
        if self._roblox_settings_applying:
            return
        if not any(
            bool(record.get("pending", False))
            for record in self._roblox_settings_records.values()
        ):
            return
        self._roblox_settings_applying = True
        self._update_roblox_settings_path_controls()
        self._roblox_settings_apply_btn.setEnabled(False)
        self._roblox_settings_reload_btn.setEnabled(False)
        roblox_settings_mod.apply_local_profile_async(
            self._bridge.roblox_settings_applied.emit
        )

    def _on_roblox_settings_applied(self, result: OperationResult):
        self._roblox_settings_applying = False
        self._update_roblox_settings_path_controls()
        self._roblox_settings_reload_btn.setEnabled(True)
        if not result:
            self._update_roblox_settings_apply_state()
            self._show_operation_error(result)
            return
        data = result.data or {}
        self._roblox_settings_file_hash = str(data.get("file_hash", ""))
        self._roblox_settings_records = {
            str(record["key"]): dict(record)
            for record in data.get("settings", [])
        }
        self._roblox_settings_pending.clear()
        self._roblox_settings_config = roblox_settings_mod.get_customization_config(
            records=self._roblox_settings_records
        )
        self._roblox_settings_pending_config = dict(self._roblox_settings_config)
        self._populate_roblox_settings_tree()
        self._roblox_settings_auto_apply_chk.blockSignals(True)
        self._roblox_settings_auto_apply_chk.setChecked(
            bool(self._roblox_settings_config.get("auto_apply", False))
        )
        self._roblox_settings_auto_apply_chk.blockSignals(False)
        self._update_roblox_settings_apply_state()

    def _on_roblox_advanced_auto_apply_toggle(self, state: int):
        enabled = state == Qt.CheckState.Checked.value
        result = roblox_settings_mod.save_advanced_auto_apply(enabled)
        if not result:
            self._roblox_settings_auto_apply_chk.blockSignals(True)
            self._roblox_settings_auto_apply_chk.setChecked(not enabled)
            self._roblox_settings_auto_apply_chk.blockSignals(False)
            self._show_operation_error(result)
            return
        self._roblox_settings_config = roblox_settings_mod.get_customization_config(
            records=self._roblox_settings_records
        )
        self._roblox_settings_pending_config = dict(
            self._roblox_settings_config
        )

    def _start_roblox_auto_apply(self):
        if self._roblox_settings_auto_applying:
            return
        self._roblox_settings_auto_applying = True
        self._update_roblox_settings_path_controls()
        roblox_settings_mod.apply_saved_customizations_async(
            None,
            self._bridge.roblox_settings_auto_applied.emit,
        )

    def _on_roblox_settings_auto_applied(self, result: OperationResult):
        self._roblox_settings_auto_applying = False
        self._update_roblox_settings_path_controls()
        if not result:
            print(
                f"[ERROR] Roblox settings Auto Apply failed: "
                f"{result.code} {result.message}"
            )
            self._show_operation_error(result)
            return
        if 4 not in self._built_pages:
            return
        data = result.data or {}
        self._roblox_settings_file_hash = str(data.get("file_hash", ""))
        self._roblox_settings_records = {
            str(record["key"]): dict(record)
            for record in data.get("settings", [])
        }
        self._roblox_settings_config = roblox_settings_mod.get_customization_config(
            records=self._roblox_settings_records
        )
        self._roblox_settings_pending_config = dict(
            self._roblox_settings_config
        )
        self._populate_roblox_settings_tree()
        self._roblox_settings_auto_apply_chk.blockSignals(True)
        self._roblox_settings_auto_apply_chk.setChecked(
            bool(self._roblox_settings_config.get("auto_apply", False))
        )
        self._roblox_settings_auto_apply_chk.blockSignals(False)
        self._update_roblox_settings_apply_state()

    def _unregister_window_grid_hotkey(self) -> None:
        if self._window_grid_hotkey_registered:
            window_grid_mod.unregister_hotkey(
                self._window_grid_hotkey_hwnd
            )
        self._window_grid_hotkey_registered = False
        self._window_grid_hotkey_hwnd = 0

    def _apply_window_grid_hotkey(self, show_error: bool = True) -> bool:
        self._unregister_window_grid_hotkey()
        settings = actions.load_ui_settings()
        if not settings.get("window_grid_enabled", False):
            return True

        sequence = str(
            settings.get(
                "window_grid_keybind",
                window_grid_mod.DEFAULT_HOTKEY,
            )
            or window_grid_mod.DEFAULT_HOTKEY
        )
        window_handle = int(self.winId())
        result = window_grid_mod.register_hotkey(window_handle, sequence)
        if result:
            self._window_grid_hotkey_registered = True
            self._window_grid_hotkey_hwnd = window_handle
            print(f"[Window Grid] Keybind enabled: {sequence}")
            return True

        print(f"[Window Grid] {result.code}: {result.message}")
        if result.code == "WINDOW_GRID_KEYBIND_INVALID":
            invalid_result = result
            default_sequence = window_grid_mod.DEFAULT_HOTKEY
            actions.save_ui_setting(
                "window_grid_keybind",
                default_sequence,
            )
            if hasattr(self, "_sett_window_grid_key_btn"):
                self._sett_window_grid_key_btn.set_sequence(
                    default_sequence
                )

            result = window_grid_mod.register_hotkey(
                window_handle,
                default_sequence,
            )
            if result:
                self._window_grid_hotkey_registered = True
                self._window_grid_hotkey_hwnd = window_handle
                print(
                    f"[Window Grid] Invalid keybind reset to "
                    f"{default_sequence}."
                )
                if show_error:
                    self._show_operation_error(invalid_result)
                return True

        actions.save_ui_setting("window_grid_enabled", False)
        if hasattr(self, "_sett_window_grid_chk"):
            self._sett_window_grid_chk.blockSignals(True)
            self._sett_window_grid_chk.setChecked(False)
            self._sett_window_grid_chk.blockSignals(False)
        if hasattr(self, "_sett_window_grid_key_btn"):
            self._sett_window_grid_key_btn.setEnabled(False)
        if show_error:
            self._show_operation_error(result)
        return False

    def _on_sett_window_grid(self, enabled: bool) -> None:
        if hasattr(self, "_sett_window_grid_key_btn"):
            self._sett_window_grid_key_btn.setEnabled(enabled)
        if enabled:
            self._apply_window_grid_hotkey()
        else:
            self._unregister_window_grid_hotkey()
            print("[Window Grid] Keybind disabled.")

    def _restore_window_grid_hotkey_after_recording(self) -> None:
        if actions.load_ui_settings().get("window_grid_enabled", False):
            self._apply_window_grid_hotkey(show_error=False)

    def _on_sett_window_grid_keybind(self, sequence: str) -> None:
        actions.save_ui_setting("window_grid_keybind", sequence)
        if actions.load_ui_settings().get("window_grid_enabled", False):
            self._apply_window_grid_hotkey()

    _HM_HIDDEN_COLOR = '@RAM_SUCCESS@'
    _HM_SHOWN_COLOR = '@RAM_ERROR@'

    def _on_headless_enable_toggled(self, enabled: bool) -> None:
        actions.save_ui_setting("headless_manager_enabled", bool(enabled))
        self._on_sett_headless_manager(enabled)

    def _on_sett_headless_manager(self, enabled: bool):
        if enabled:
            self._start_headless_manager()
        else:
            self._stop_headless_manager()

    def _on_sett_headless_interval(self, value: int) -> None:
        actions.save_ui_setting(headless_manager_mod.SCAN_INTERVAL_SETTING, int(value))
        if self._headless_manager is not None:
            self._headless_manager.set_scan_interval(value)

    def _start_headless_manager(self) -> None:
        if self._headless_manager is not None:
            return
        settings = actions.load_ui_settings()
        self._headless_manager = headless_manager_mod.HeadlessManager(
            on_update=lambda rows: self._bridge.headless_update.emit(rows),
            scan_interval=headless_manager_mod.get_scan_interval(settings),
            manager=getattr(self, "manager", None),
            auto_hide=headless_manager_mod.get_auto_hide(settings),
        )
        self._headless_manager.start()
        print("[INFO] Headless Manager started.")
        if hasattr(self, "_headless_list"):
            self._refresh_headless_list([])

    def _stop_headless_manager(self) -> None:
        if self._headless_manager is None:
            return
        self._headless_manager.stop(restore=True)
        self._headless_manager = None
        self._headless_latest_rows = []
        if hasattr(self, "_headless_list"):
            self._refresh_headless_list([])
        print("[INFO] Headless Manager stopped, Roblox windows restored.")

    def _set_headless_auto_hide(self, usernames: list[str], enabled: bool, notify: bool = True) -> None:
        current = headless_manager_mod.get_auto_hide(actions.load_ui_settings())
        updated = headless_manager_mod.set_auto_hide_value(current, usernames, enabled)
        actions.save_ui_setting(headless_manager_mod.AUTO_HIDE_SETTING, updated)
        names = ", ".join(usernames)
        print(f"[INFO] Auto Hide {'on' if enabled else 'off'} for {names}.")
        manager = self._headless_manager
        if manager is not None:
            manager.set_auto_hide(updated)
            if enabled:
                hidden = set(manager.hide_accounts_now(usernames))
                for row in self._headless_latest_rows:
                    if row.get("pid") in hidden:
                        row["hidden"] = True
                if hidden:
                    print(f"[INFO] Hid {len(hidden)} running Roblox window(s) now.")
                # also catches clients the last scan had not matched to an account yet
                manager.rescan_now()
        elif enabled and notify:
            reply = QMessageBox.question(
                self,
                "Headless Manager Is Off",
                "Auto Hide is saved, but windows are only hidden while the Headless Manager is on.\n\n"
                "Turn on the Headless Manager now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._enable_headless_manager()
        if hasattr(self, "_headless_list"):
            self._refresh_headless_list(self._headless_latest_rows)

    def _enable_headless_manager(self) -> None:
        chk = getattr(self, "_headless_enable_chk", None)
        if chk is not None:
            chk.setChecked(True)  # saves the setting and starts the manager
        else:
            actions.save_ui_setting("headless_manager_enabled", True)
            self._start_headless_manager()

    def _headless_on_add_auto_hide(self) -> None:
        current = headless_manager_mod.get_auto_hide(actions.load_ui_settings())
        dialog = _HeadlessAutoHideAddDialog(self.manager, current, self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected_accounts:
                self._set_headless_auto_hide(dialog.selected_accounts, True)
        finally:
            dialog.deleteLater()

    def _headless_selected_rows(self) -> list[dict]:
        lst = getattr(self, "_headless_list", None)
        if not lst:
            return []
        rows = []
        for it in lst.selectedItems():
            data = it.data(Qt.ItemDataRole.UserRole)
            if isinstance(data, dict):
                rows.append(data)
        return rows

    def _headless_selected_pids(self) -> list[int]:
        return [r["pid"] for r in self._headless_selected_rows() if r.get("pid")]

    def _on_headless_update(self, rows: list[dict]):
        if self._headless_manager is None:
            return
        self._headless_latest_rows = [dict(row) for row in rows]
        if hasattr(self, "_headless_list"):
            self._refresh_headless_list(rows)

    def _headless_build_rows(self, running: list[dict], auto_hide=None) -> list[dict]:
        accounts = getattr(getattr(self, "manager", None), "accounts", None)
        accounts = accounts if isinstance(accounts, dict) else {}
        auto = {str(n).lower(): str(n) for n in (auto_hide or ())}
        by_name: dict[str, list[dict]] = {}
        for r in running:
            by_name.setdefault(str(r.get("username", "")).lower(), []).append(r)

        rows: list[dict] = []

        def _add(name: str, user_id: str) -> None:
            clients = by_name.pop(name.lower(), [])
            if not clients:
                rows.append({"key": f"acct:{name}", "pid": None, "username": name,
                             "user_id": user_id, "hidden": False})
            for r in clients:
                rows.append({"key": f"pid:{r['pid']}", "pid": r["pid"], "username": name,
                             "user_id": str(r.get("user_id") or user_id), "hidden": bool(r.get("hidden"))})

        for name, data in list(accounts.items()):
            if name.lower() in auto or name.lower() in by_name:
                auto.pop(name.lower(), None)
                _add(name, str(data.get("user_id") or "") if isinstance(data, dict) else "")
        for name in sorted(auto.values(), key=str.lower):
            # Auto Hide account that is not saved in RAM
            _add(name, "")
        for clients in list(by_name.values()):
            for r in clients:
                rows.append({"key": f"pid:{r['pid']}", "pid": r["pid"], "username": r.get("username", ""),
                             "user_id": str(r.get("user_id") or ""), "hidden": bool(r.get("hidden"))})
        return rows

    def _refresh_headless_list(self, running: list[dict]):
        lst = self._headless_list
        selected = {r.get("key") for r in self._headless_selected_rows()}
        cur_item = lst.currentItem()
        cur_data = cur_item.data(Qt.ItemDataRole.UserRole) if cur_item else None
        cur_key = cur_data.get("key") if isinstance(cur_data, dict) else None
        scroll_value = lst.verticalScrollBar().value()
        lst.clear()
        self._headless_avatar_labels.clear()

        manager = self._headless_manager
        auto_names = headless_manager_mod.get_auto_hide(actions.load_ui_settings())
        auto_saved = {n.lower() for n in auto_names}
        rows = self._headless_build_rows(running if manager is not None else [], auto_names)

        if not rows:
            empty = QListWidgetItem(
                "No Auto Hide accounts or running clients, press Add Auto Hide Account."
                if manager is not None else
                "No Auto Hide accounts, press Add Auto Hide Account."
            )
            theme_runtime.bind_foreground(empty, 'MUTED')
            empty.setFlags(empty.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            lst.addItem(empty)
            return

        AV = avatars.AVATAR_SIZE
        ITEM_H = AV + 6

        for row_data in rows:
            username = row_data["username"]
            pid = row_data["pid"]
            item = QListWidgetItem("")
            item.setSizeHint(QSize(0, ITEM_H))
            item.setData(Qt.ItemDataRole.UserRole, row_data)

            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(4, 0, 6, 0)
            row_lay.setSpacing(6)

            av_lbl = QLabel()
            av_lbl.setFixedSize(AV, AV)
            av_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
            theme_runtime.bind_placeholder(av_lbl, AV)
            row_lay.addWidget(av_lbl)
            self._headless_avatar_labels[row_data["key"]] = av_lbl

            name_lbl = QLabel(username)
            name_lbl.setObjectName("accountName")
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            row_lay.addWidget(name_lbl)

            sep = QLabel("|")
            sep.setObjectName("noteSep")
            sep.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            row_lay.addWidget(sep)

            if manager is None:
                status_str, status_color = "off", theme_styles.MUTED
                status_tip = "Turn on Enable Headless Manager to hide or show this window."
            elif pid is None:
                status_str, status_color = "not running", theme_styles.MUTED
                status_tip = "No Roblox client was found for this account."
            elif row_data["hidden"]:
                status_str, status_color = "hidden", self._HM_HIDDEN_COLOR
                status_tip = f"Window hidden (PID {pid})"
            else:
                status_str, status_color = "shown", self._HM_SHOWN_COLOR
                status_tip = f"Window shown (PID {pid})"
            status_lbl = QLabel(status_str)
            status_lbl.setToolTip(status_tip)
            status_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            theme_runtime.bind_style(status_lbl, f'color: {status_color}; font-size: 10px;')
            row_lay.addWidget(status_lbl)

            row_lay.addStretch(1)

            if username.lower() in auto_saved:
                auto_lbl = QLabel("Auto Hide")
                auto_lbl.setToolTip("This account's window is hidden every time it opens.")
                auto_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
                theme_runtime.bind_style(auto_lbl, f'color: {theme_styles.NOTE}; font-size: 10px;')
                row_lay.addWidget(auto_lbl)

            row.setFixedHeight(ITEM_H)
            lst.addItem(item)
            lst.setItemWidget(item, row)

        for i in range(lst.count()):
            it = lst.item(i)
            data = it.data(Qt.ItemDataRole.UserRole) if it else None
            key = data.get("key") if isinstance(data, dict) else None
            if key and key == cur_key:
                lst.setCurrentItem(it)
            if key in selected:
                it.setSelected(True)
        lst.verticalScrollBar().setValue(scroll_value)

        self._headless_load_avatars_async(rows)

    def _headless_load_avatars_async(self, rows: list[dict]):
        for row_data in rows:
            key = row_data["key"]
            user_id = row_data.get("user_id")
            if key not in self._headless_avatar_labels or not user_id or user_id == "0":
                continue
            avatars.fetch_avatar_async(
                user_id, row_data.get("username"),
                on_done=lambda u, b, k=key: self._bridge.headless_avatar_ready.emit(k, b),
            )

    def _on_headless_avatar_ready(self, key: str, img_bytes: object):
        try:
            pix = self._make_circular_pixmap(bytes(img_bytes), avatars.AVATAR_SIZE)
            if pix.isNull():
                return
            lbl = self._headless_avatar_labels.get(key)
            if lbl is not None:
                lbl.setPixmap(pix)
        except Exception:
            pass

    def _headless_on_context_menu(self, pos):
        item = self._headless_list.itemAt(pos)
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        if not item.isSelected():
            self._headless_list.clearSelection()
            self._headless_list.setCurrentItem(item)

        rows = self._headless_selected_rows()
        manager = self._headless_manager
        pids = [r["pid"] for r in rows if r.get("pid")] if manager is not None else []
        any_shown = any(not manager.is_hidden(p) for p in pids)
        any_hidden = any(manager.is_hidden(p) for p in pids)

        usernames = sorted({r["username"] for r in rows if r.get("username")}, key=str.lower)
        auto_saved = {n.lower() for n in headless_manager_mod.get_auto_hide(actions.load_ui_settings())}
        auto_on = bool(usernames) and all(name.lower() in auto_saved for name in usernames)

        menu = QMenu(self)
        act_hide = menu.addAction("Hide")
        act_hide.setEnabled(any_shown)
        act_show = menu.addAction("Show")
        act_show.setEnabled(any_hidden)
        if manager is None:
            act_hide.setText("Hide (Headless Manager is off)")
            act_show.setText("Show (Headless Manager is off)")
        elif not pids:
            act_hide.setText("Hide (not running)")
            act_show.setText("Show (not running)")
        menu.addSeparator()
        act_auto = menu.addAction("Remove from Auto Hide" if auto_on else "Add to Auto Hide")
        act_auto.setEnabled(bool(usernames))

        chosen = menu.exec(self._headless_list.mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == act_auto:
            self._set_headless_auto_hide(usernames, not auto_on)
        elif chosen in (act_hide, act_show) and manager is not None:
            hide = chosen == act_hide
            for p in pids:
                manager.set_hidden(p, hide)
            for r in self._headless_latest_rows:
                if r.get("pid") in pids:
                    r["hidden"] = hide
            self._refresh_headless_list(self._headless_latest_rows)

    def _start_update_check(self) -> None:
        if not actions.load_ui_settings().get("check_updates_on_startup", True):
            return
        def _worker():
            result = updater_mod.get_latest_release()
            if not result:
                print(f"[INFO] Update check failed: {result.detail}")
                return
            latest = result.data["version"]
            skipped = actions.load_ui_settings().get(SKIPPED_UPDATE_SETTING, "")
            if updater_mod.is_newer(APP_VERSION, latest) and latest != skipped:
                self._latest_release = result.data
                self._bridge.update_available.emit(latest)
        threading.Thread(target=_worker, daemon=True, name="UpdateCheck").start()

    def _on_check_updates_now(self) -> None:
        self._sett_update_now_btn.setEnabled(False)
        self._sett_update_now_btn.setText("Checking...")

        def _worker():
            self._bridge.update_check_finished.emit(updater_mod.get_latest_release())

        threading.Thread(target=_worker, daemon=True, name="UpdateCheckNow").start()

    def _on_update_check_finished(self, result) -> None:
        self._sett_update_now_btn.setEnabled(True)
        self._sett_update_now_btn.setText("Check for Updates Now")
        if not result:
            self._show_operation_error(result)
            return
        latest = result.data["version"]
        if updater_mod.is_newer(APP_VERSION, latest):
            self._latest_release = result.data
            self._show_update_dialog(latest)
        else:
            _show_info(self, "Up to Date", f"You are running the latest version (v{APP_VERSION}).")

    def _on_update_available(self, latest_version: str) -> None:
        self._show_update_dialog(latest_version)

    def _show_update_dialog(self, latest_version: str) -> None:
        release = getattr(self, "_latest_release", None) or {}
        notes = release.get("notes", "") if release.get("version") == latest_version else ""
        dlg = QDialog(self)
        dlg.setWindowTitle("Update Available")
        dlg.setFixedSize(440, 420 if notes else 290)
        theme_runtime.bind_style(dlg, f"""
            QDialog {{ background: {theme_styles.BG}; }}
            QLabel {{ color: {theme_styles.TEXT}; background: transparent; }}
            QPushButton {{ background: {theme_styles.INPUT}; color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; border-radius: 0; padding: 6px 14px; font-size: 12px; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; border-color: #444; }}
            QPushButton:disabled {{ color: #666; }}
            """)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(12)

        # Header
        hdr = QLabel("Update Available")
        theme_runtime.bind_style(hdr, 'font-size: 15px; font-weight: 700; color: @RAM_TEXT@;')
        lay.addWidget(hdr)

        # Version Info Card
        card = QFrame()
        theme_runtime.bind_style(card, f'QFrame {{ background: {theme_styles.PANEL}; border: none; }}')
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(14, 10, 14, 10)
        card_lay.setSpacing(4)
        lbl_cur = QLabel(f"Your version is outdated:  v{APP_VERSION}")
        theme_runtime.bind_style(lbl_cur, f'color: {theme_styles.MUTED}; font-size: 12px;')
        lbl_new = QLabel(f"Latest version:  v{latest_version}")
        theme_runtime.bind_style(lbl_new, f'color: {theme_styles.ACCENT_TEXT}; font-size: 13px; font-weight: 600;')
        card_lay.addWidget(lbl_cur)
        card_lay.addWidget(lbl_new)
        lay.addWidget(card)

        if notes:
            notes_view = QTextEdit()
            notes_view.setReadOnly(True)
            notes_view.setPlainText(notes)
            notes_view.setAccessibleName("Release notes")
            theme_runtime.bind_style(notes_view, f'QTextEdit {{ background: {theme_styles.INPUT}; color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; font-size: 11px; }}')
            lay.addWidget(notes_view, 1)

        # Progress download button (mimics chromium bar)
        dl_btn = QPushButton("Download Automatically")
        dl_btn.setFixedHeight(34)
        lay.addWidget(dl_btn)

        # Status label
        status_lbl = QLabel("")
        theme_runtime.bind_style(status_lbl, f'color: {theme_styles.MUTED}; font-size: 11px;')
        status_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(status_lbl)

        # Bottom buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        manual_btn = QPushButton("Manual Download")
        skip_btn = QPushButton("Skip This Version")
        skip_btn.setToolTip("Do not show this update again. A newer version will still be offered.")
        ignore_btn = QPushButton("Ignore")
        btn_row.addWidget(manual_btn)
        btn_row.addWidget(skip_btn)
        btn_row.addWidget(ignore_btn)
        lay.addLayout(btn_row)

        # Helpers for the chromium-style progress bar
        def _set_progress(pct: int) -> None:
            pct = max(0, min(100, pct))
            dl_btn.setText(f"Downloading...  {pct}%")
            if pct == 0:
                theme_runtime.bind_style(dl_btn, '')
            else:
                a = f"{pct / 100:.4f}"
                b = f"{min(pct / 100 + 0.001, 1.0):.4f}"
                theme_runtime.bind_style(dl_btn, f"""
                    QPushButton {{ background: qlineargradient( x1:0, y1:0, x2:1, y2:0, stop:0 {theme_styles.ACCENT_SOFT}, stop:{a} {theme_styles.ACCENT_SOFT}, stop:{b} {theme_styles.INPUT}, stop:1 {theme_styles.INPUT} ); color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; border-radius: 4px;}}
                    """)

        def _set_buttons_enabled(enabled: bool) -> None:
            dl_btn.setEnabled(enabled)
            manual_btn.setEnabled(enabled)
            skip_btn.setEnabled(enabled)
            ignore_btn.setEnabled(enabled)

        # Download signal connections
        def _on_progress(pct: int) -> None:
            _set_progress(pct)

        def _on_done(success: bool, err: str) -> None:
            try:
                self._bridge.update_progress.disconnect(_on_progress)
                self._bridge.update_done.disconnect(_on_done)
            except RuntimeError:
                pass
            if success:
                dl_btn.setText("Downloaded. Closing...")
                theme_runtime.bind_style(dl_btn, f'QPushButton {{ background: @RAM_SUCCESS_SURFACE@; color: {theme_styles.TEXT}; border: 1px solid @RAM_SUCCESS_BORDER@; border-radius: 4px; }}')
                status_lbl.setText("The app will close and install the update.")
                dlg.setEnabled(False)
                QTimer.singleShot(1500, self._quit_for_update)
            else:
                _set_buttons_enabled(True)
                dl_btn.setText("Download Automatically")
                theme_runtime.bind_style(dl_btn, '')
                status_lbl.setText(f"Download failed: {err}")

        # Button actions
        def _on_download_clicked() -> None:
            _set_buttons_enabled(False)
            _set_progress(0)
            status_lbl.setText("Starting download...")
            try:
                self._bridge.update_progress.disconnect()
            except RuntimeError:
                pass
            try:
                self._bridge.update_done.disconnect()
            except RuntimeError:
                pass
            self._bridge.update_progress.connect(_on_progress)
            self._bridge.update_done.connect(_on_done)
            updater_mod.download_update(
                on_progress=lambda p: self._bridge.update_progress.emit(p),
                on_done=lambda ok, e: self._bridge.update_done.emit(ok, e),
            )

        dl_btn.clicked.connect(_on_download_clicked)
        manual_btn.clicked.connect(lambda: (
            webbrowser.open(updater_mod.RELEASES_PAGE),
            dlg.accept(),
        ))
        skip_btn.clicked.connect(lambda: (
            actions.save_ui_setting(SKIPPED_UPDATE_SETTING, latest_version),
            dlg.accept(),
        ))
        ignore_btn.clicked.connect(dlg.accept)

        dlg.exec()

    # Cookie Validator
    def _start_cookie_validator(self) -> None:
        if self._cv_validator is not None and self._cv_validator.is_alive():
            return
        settings = actions.load_ui_settings()
        if not self._cv_mod.validation_enabled(settings):
            print("[INFO] Cookie validation on startup is turned off.")
            return
        self._cv_validator = self._cv_mod.CookieValidator(
            self.manager,
            on_result=lambda u, status: self._bridge.cookie_validated.emit(
                u,
                status,
            ),
            delay_sec=self._cv_mod.get_validation_delay(settings),
        )
        self._cv_validator.start()

    def _on_cookie_validated(self, username: str, status: str) -> None:
        self._cookie_checks[username] = (status, time.time())
        self._apply_cookie_status_to_row(
            username,
            self._is_account_invalid(username),
        )

    def _on_check_cookies(self, usernames: list[str]) -> None:
        if self._cv_validator is not None and self._cv_validator.is_alive():
            QMessageBox.information(
                self,
                "Cookie Check Running",
                "A cookie check is already running. Try again when it finishes.",
            )
            return
        targets = [u for u in usernames if u in self.manager.accounts]
        if not targets:
            return
        print(f"[INFO] Checking cookies for {len(targets)} account(s)...")
        settings = actions.load_ui_settings()
        started = time.time()
        self._cv_validator = self._cv_mod.CookieValidator(
            self.manager,
            on_result=lambda u, status: self._bridge.cookie_validated.emit(u, status),
            on_done=lambda: self._bridge.cookie_check_done.emit((list(targets), started)),
            delay_sec=self._cv_mod.get_validation_delay(settings),
            usernames=targets,
        )
        self._cv_validator.start()

    def _cookie_check_status(self, username: str, since: float) -> str:
        # old results count as unknown
        status, checked_at = self._cookie_checks.get(username, (self._cv_mod.UNKNOWN, 0.0))
        return status if checked_at >= since else self._cv_mod.UNKNOWN

    def _on_cookie_check_done(self, payload) -> None:
        usernames, started = payload
        if len(usernames) == 1:
            username = usernames[0]
            text = {
                self._cv_mod.VALID: f"The cookie for {username} is valid.",
                self._cv_mod.INVALID: f"The cookie for {username} was rejected by Roblox.",
            }.get(
                self._cookie_check_status(username, started),
                f"The cookie for {username} could not be verified. Check the console for details.",
            )
        else:
            statuses = [self._cookie_check_status(u, started) for u in usernames]
            text = (
                f"Checked {len(usernames)} accounts.\n\n"
                f"Valid: {statuses.count(self._cv_mod.VALID)}\n"
                f"Invalid: {statuses.count(self._cv_mod.INVALID)}\n"
                f"Could not verify: {statuses.count(self._cv_mod.UNKNOWN)}"
            )
        QMessageBox.information(self, "Cookie Check", text)

    def _cookie_status_tooltip(self, username: str, flagged: bool) -> str:
        lines = []
        if flagged:
            lines += [
                "Cookie validation received repeated unauthorized responses.",
                "You can still try launching this account.",
            ]
        check = self._cookie_checks.get(username)
        if check is not None:
            status, checked_at = check
            label = {
                self._cv_mod.VALID: "valid",
                self._cv_mod.INVALID: "invalid",
            }.get(status, "could not verify")
            stamp = time.strftime("%H:%M:%S", time.localtime(checked_at))
            lines.append(f"Last cookie check: {stamp}, {label}")
        return "\n".join(lines)

    def _apply_cookie_status_to_row(self, username: str, flagged: bool) -> None:
        badge = self._invalid_badges.get(username)
        if badge is None and flagged:
            container = self._account_avatar_containers.get(username)
            if container is not None:
                badge = self._create_invalid_badge(container)
                self._invalid_badges[username] = badge
        if badge is not None:
            badge.setVisible(flagged)
        name_label = self._account_name_labels.get(username)
        if name_label is not None:
            theme_runtime.bind_style(name_label, 'color: @RAM_WARNING@; font-style: italic;' if flagged else '')
            name_label.setToolTip(self._cookie_status_tooltip(username, flagged))
        row = self._account_rows.get(username)
        if row is not None:
            theme_runtime.bind_style(row, 'QWidget { background: rgba(200, 50, 50, 0.06); }' if flagged else '')

    def _is_account_invalid(self, username: str) -> bool:
        data = self.manager.accounts.get(username)
        return self._cv_mod.is_flagged(data) if isinstance(data, dict) else False

    def _guard_invalid(self, usernames: list[str]) -> bool:
        bad = [u for u in usernames if self._is_account_invalid(u)]
        if not bad:
            return True
        names = ", ".join(bad)
        reply = QMessageBox.question(
            self,
            "Cookie May Be Invalid",
            f"The following account(s) received repeated unauthorized "
            f"responses during cookie validation:\n\n  {names}\n\n"
            "Would you like to try launching anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _start_presence_scanner(self) -> None:
        if self._presence_scanner is not None:
            return
        self._presence_scanner = self._presence_mod.PresenceScanner(
            self.manager,
            on_update=lambda snapshot: self._bridge.presence_update.emit(snapshot),
            interval_sec=5,
        )
        self._presence_scanner.start()
        print("[INFO] Account Activity Monitor started.")

    def _stop_presence_scanner(self) -> None:
        if self._presence_scanner is None:
            self._online_usernames = set()
            self._activity_snapshot = {}
            self._update_presence_dots()
            self._update_activity_rows()
            return
        self._presence_scanner.stop()
        self._presence_scanner = None
        self._online_usernames = set()
        self._activity_snapshot = {}
        self._update_presence_dots()
        self._update_activity_rows()
        print("[INFO] Account Activity Monitor stopped.")

    def _on_presence_update(self, snapshot: object) -> None:
        if isinstance(snapshot, dict):
            self._activity_snapshot = {
                str(username): dict(metrics)
                for username, metrics in snapshot.items()
                if isinstance(metrics, dict)
            }
        else:
            self._activity_snapshot = {}
        self._online_usernames = set(self._activity_snapshot)
        self._update_presence_dots()
        self._update_activity_rows()

    def _update_presence_dots(self) -> None:
        for username, dot in self._presence_dots.items():
            dot.setVisible(username in self._online_usernames)

    def _update_activity_rows(self) -> None:
        for username, container in self._activity_widgets.items():
            metrics = self._activity_snapshot.get(username)
            if not metrics:
                container.setVisible(False)
                continue

            ram_mb = float(metrics.get("ram_mb", 0.0) or 0.0)
            cpu_percent = float(metrics.get("cpu_percent", 0.0) or 0.0)
            ram_text = (
                f"{ram_mb:.0f} MB"
                if metrics.get("ram_available", False)
                else "N/A"
            )
            cpu_text = (
                f"{cpu_percent:.1f}%"
                if metrics.get("cpu_available", False)
                else "N/A"
            )
            labels = self._activity_labels.get(username)
            if labels is not None:
                ram_label, cpu_label = labels
                if ram_label.text() != ram_text:
                    ram_label.setText(ram_text)
                if cpu_label.text() != cpu_text:
                    cpu_label.setText(cpu_text)
            container.setVisible(True)

    # RAM boost background worker
    def _start_ram_boost(self):
        if getattr(self, "_ram_boost_running", False):
            return
        self._ram_boost_running = True
        self._ram_boost_stop = False
        def _worker():
            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            print("[INFO] RAM boost started")
            while not self._ram_boost_stop:
                try:
                    limit_mb = int(actions.load_ui_settings().get("optimize_roblox_ram_limit_mb", 750))
                    current_pids = set()
                    for proc in psutil.process_iter(["pid", "name"]):
                        if proc.info["name"] and proc.info["name"].lower() == "robloxplayerbeta.exe":
                            current_pids.add(proc.info["pid"])
                    for pid in current_pids:
                        try:
                            mem_mb = psutil.Process(pid).memory_info().rss / 1024 / 1024
                            if mem_mb >= limit_mb:
                                h = kernel32.OpenProcess(0x1F0FFF, False, pid)
                                if h:
                                    psapi.EmptyWorkingSet(h)
                                    kernel32.CloseHandle(h)
                                    print(f"[INFO] Trimmed RAM for Roblox PID {pid} ({mem_mb:.0f} MB)")
                        except Exception:
                            pass
                except Exception as e:
                    print(f"[ERROR] RAM boost error: {e}")
                time.sleep(15)
            self._ram_boost_running = False
            print("[INFO] RAM boost stopped")
        threading.Thread(target=_worker, daemon=True, name="RamBoost").start()

    def _stop_ram_boost(self):
        self._ram_boost_stop = True

    # Rename Roblox Windows worker
    def _start_rename_windows(self):
        if self._window_renamer is not None:
            return
        self._window_renamer = window_renamer_mod.RobloxWindowRenamer(
            self.manager,
            title_mode=actions.get_ui_setting(
                "rename_roblox_windows_mode",
                "username",
            ),
        )
        self._window_renamer.start()

    def _stop_rename_windows(self):
        renamer = self._window_renamer
        self._window_renamer = None
        if renamer is not None:
            renamer.stop()

    def _on_sett_browse_launcher(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Launcher", "", "Executables (*.exe);;All files (*)"
        )
        if path:
            self._sett_custom_launcher_edit.setText(path)
            actions.save_ui_setting(
                "custom_roblox_launcher_path",
                path,
            )

    def _on_sett_roblox_downloader_customizations(self, enabled: bool):
        if hasattr(self, "_sett_roblox_downloader_version_edit"):
            self._sett_roblox_downloader_version_edit.setEnabled(enabled)
        if hasattr(self, "_sett_roblox_downloader_location_edit"):
            self._sett_roblox_downloader_location_edit.setEnabled(enabled)
        if hasattr(self, "_sett_roblox_downloader_browse_btn"):
            self._sett_roblox_downloader_browse_btn.setEnabled(enabled)

    def _on_sett_browse_roblox_download_path(self):
        current_path = self._sett_roblox_downloader_location_edit.text().strip()
        if not current_path:
            current_path = roblox_downloader_mod.get_default_versions_path()
        path = QFileDialog.getExistingDirectory(
            self,
            "Select Roblox Versions Folder",
            current_path,
        )
        if path:
            self._sett_roblox_downloader_location_edit.setText(path)

    def _on_sett_download_roblox(self):
        button = self._sett_roblox_downloader_btn
        customizations_enabled = (
            self._sett_roblox_downloader_custom_chk.isChecked()
        )
        version_value = self._sett_roblox_downloader_version_edit.text()
        location_path = self._sett_roblox_downloader_location_edit.text()

        button.setEnabled(False)
        button.setText("0%")
        self._sett_roblox_downloader_custom_chk.setEnabled(False)
        self._sett_roblox_downloader_version_edit.setEnabled(False)
        self._sett_roblox_downloader_location_edit.setEnabled(False)
        self._sett_roblox_downloader_browse_btn.setEnabled(False)

        def _worker():
            success, result_type, message = roblox_downloader_mod.download_roblox(
                version_value,
                location_path,
                customizations_enabled,
                progress_callback=(
                    lambda percent, text: self._bridge.roblox_download_progress.emit(
                        percent,
                        text,
                    )
                ),
            )
            self._bridge.roblox_download_done.emit(
                success,
                result_type,
                message,
            )

        threading.Thread(
            target=_worker,
            daemon=True,
            name="roblox-downloader",
        ).start()

    def _on_roblox_download_progress(self, percent: int, operation: str):
        if not hasattr(self, "_sett_roblox_downloader_btn"):
            return
        button = self._sett_roblox_downloader_btn
        filled = max(0, min(100, int(percent)))
        button.setText(f"{filled}%")
        button.setToolTip(operation)
        if filled == 0:
            theme_runtime.bind_style(button, f"""
                QPushButton {{ background: {theme_styles.INPUT}; color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; border-radius: 0; text-align: center; }}
                """)
            return

        stop_a = f"{filled / 100:.4f}"
        stop_b = f"{min(filled / 100 + 0.001, 1.0):.4f}"
        theme_runtime.bind_style(button, f"""
            QPushButton {{ background: qlineargradient( x1:0, y1:0, x2:1, y2:0, stop:0 {theme_styles.ACCENT_SOFT}, stop:{stop_a} {theme_styles.ACCENT_SOFT}, stop:{stop_b} {theme_styles.INPUT}, stop:1 {theme_styles.INPUT} ); color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; border-radius: 0; text-align: center;}}
            """)

    def _on_roblox_download_done(
        self,
        success: bool,
        result_type: str,
        message: str,
    ):
        if not hasattr(self, "_sett_roblox_downloader_btn"):
            return

        button = self._sett_roblox_downloader_btn
        button.setText("Download Latest Roblox")
        button.setEnabled(True)
        button.setToolTip(
            "Download and extract the selected WindowsPlayer deployment."
        )
        theme_runtime.bind_style(button, f"""
            QPushButton {{ background: {theme_styles.INPUT}; color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; border-radius: 0; text-align: center; }}
            QPushButton:hover {{ background: {theme_styles.SELECT}; }}
            """)

        self._sett_roblox_downloader_custom_chk.setEnabled(True)
        customizations_enabled = (
            self._sett_roblox_downloader_custom_chk.isChecked()
        )
        self._sett_roblox_downloader_version_edit.setEnabled(
            customizations_enabled
        )
        self._sett_roblox_downloader_location_edit.setEnabled(
            customizations_enabled
        )
        self._sett_roblox_downloader_browse_btn.setEnabled(
            customizations_enabled
        )

        if success and result_type == "already_exists":
            QMessageBox.information(
                self,
                "Roblox Downloader",
                "The latest Roblox version has already been downloaded.\n\n"
                f"{message}",
            )
        elif success:
            QMessageBox.information(
                self,
                "Roblox Downloader",
                "Roblox was downloaded successfully.\n\n"
                f"Location:\n{message}",
            )
        else:
            QMessageBox.critical(
                self,
                "Roblox Downloader",
                f"Failed to download Roblox.\n\n{message}",
            )

    def _set_chromium_button_idle(self) -> None:
        if not hasattr(self, "_sett_chromium_btn"):
            return
        installed = bool(chromium_mod.validate_chromium())
        self._sett_chromium_btn.setText(
            "Reinstall Chromium" if installed else "Download Chromium"
        )
        self._sett_chromium_btn.setEnabled(True)
        theme_runtime.bind_style(self._sett_chromium_btn, '')

    def _start_chromium_status_check(self) -> None:
        chromium_mod.check_chromium_status(
            lambda result: self._bridge.chromium_status.emit(result)
        )

    def _on_chromium_status(self, result) -> None:
        operation_result = ensure_result(
            result,
            failure_code="CHROMIUM_STATUS_FAILED",
            failure_title="Chromium Check Failed",
            failure_message="The latest Chromium version could not be checked.",
        )
        if not operation_result:
            print(
                f"[WARNING] Chromium status check failed: "
                f"{operation_result.code}: {operation_result.detail}"
            )
            return
        if self._chromium_download_active:
            return

        self._chromium_status_result = operation_result
        if not hasattr(self, "_sett_chromium_btn"):
            return

        data = operation_result.data or {}
        installed = bool(data.get("installed"))
        installed_build = str(data.get("installed_build", "") or "")
        latest_build = str(data.get("latest_build", "") or "")
        outdated = bool(data.get("outdated"))

        self._sett_chromium_btn.setText(
            "Reinstall Chromium" if installed else "Download Chromium"
        )
        if installed:
            if outdated:
                detail = (
                    f"Installed snapshot: {installed_build}\n"
                    f"Latest snapshot: {latest_build}\n"
                    "Reinstall Chromium to update it."
                )
            else:
                detail = (
                    f"Installed snapshot: {installed_build or 'Unknown'}\n"
                    f"Latest snapshot: {latest_build}\n"
                    "You can reinstall Chromium with a clean copy."
                )
        else:
            detail = (
                f"Latest snapshot: {latest_build}\n"
                "Download portable Chromium and its matching ChromeDriver."
            )
        self._sett_chromium_btn.setToolTip(detail)

    def _on_chromium_progress(self, pct: int, label: str) -> None:
        if not hasattr(self, "_sett_chromium_btn"):
            return
        btn = self._sett_chromium_btn
        btn.setText(label if label else f"{pct}%")
        filled = max(0, min(100, pct))
        if filled == 0:
            theme_runtime.bind_style(btn, f'QPushButton {{ background: {theme_styles.INPUT}; color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; text-align: center; }}')
            return

        stop_a = f"{filled / 100:.4f}"
        stop_b = f"{min(filled / 100 + 0.001, 1.0):.4f}"
        theme_runtime.bind_style(btn, f"""
            QPushButton {{ background: qlineargradient( x1:0, y1:0, x2:1, y2:0, stop:0 {theme_styles.ACCENT_SOFT}, stop:{stop_a} {theme_styles.ACCENT_SOFT}, stop:{stop_b} {theme_styles.INPUT}, stop:1 {theme_styles.INPUT} ); color: {theme_styles.TEXT}; border: 1px solid {theme_styles.LINE}; text-align: center;}}
            """)

    def _on_chromium_done(self, result) -> None:
        self._chromium_download_active = False
        operation_result = ensure_result(
            result,
            failure_code="CHROMIUM_DOWNLOAD_FAILED",
            failure_title="Chromium Download Failed",
            failure_message="Chromium could not be downloaded.",
        )
        self._set_chromium_button_idle()
        if operation_result:
            print("[INFO] Chromium download and extraction complete.")
            return

        print(
            f"[ERROR] Chromium download failed: "
            f"{operation_result.code}: {operation_result.detail}"
        )
        self._show_operation_error(operation_result)

    def _on_sett_dl_chromium(self):
        if self._chromium_download_active:
            return

        target_exe = chromium_mod.get_chromium_path()
        action = (
            "Reinstall"
            if bool(chromium_mod.validate_chromium())
            else "Download"
        )
        print(f"[INFO] {action} requested. Target: {target_exe}")

        self._chromium_download_active = True
        self._sett_chromium_btn.setEnabled(False)
        self._sett_chromium_btn.setText("0%")
        print("[INFO] Starting Chromium download thread...")

        chromium_mod.download_chromium(
            lambda percent, label: self._bridge.chromium_progress.emit(
                percent,
                label,
            ),
            lambda result: self._bridge.chromium_done.emit(result),
        )

    def _on_sett_switch_encryption(self):
        method_labels = {"hardware": "Hardware", "password": "Password", "none": "No Encryption"}
        current_method = self.manager.get_encryption_method() or "none"

        other_methods = [m for m in ("hardware", "password", "none") if m != current_method]
        choice, ok = QInputDialog.getItem(
            self, "Switch Encryption Method",
            f"Current method: {method_labels[current_method]}\n"
            "Choose the new encryption method:",
            [method_labels[m] for m in other_methods], 0, False,
        )
        if not ok or not choice:
            return
        new_method = other_methods[[method_labels[m] for m in other_methods].index(choice)]

        new_password = None
        if new_method == "password":
            while True:
                pw1, ok1 = QInputDialog.getText(
                    self, "Set Password", "Enter new password (min. 8 characters):",
                    QLineEdit.EchoMode.Password,
                )
                if not ok1:
                    return
                if len(pw1) < 8:
                    QMessageBox.warning(self, "Invalid Password", "Password must be at least 8 characters.")
                    continue
                pw2, ok2 = QInputDialog.getText(
                    self, "Confirm Password", "Confirm new password:",
                    QLineEdit.EchoMode.Password,
                )
                if not ok2:
                    return
                if pw1 != pw2:
                    QMessageBox.warning(self, "Password Mismatch", "Passwords do not match.")
                    continue
                new_password = pw1
                break

        if new_method == "none":
            reply = QMessageBox.warning(
                self, "No Encryption",
                "Your account data will be stored in plain text.\n"
                "Anyone with access to your files can read your cookies.\n\n"
                "Are you sure you want to continue without encryption?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
        else:
            reply = QMessageBox.question(
                self, "Switch Encryption Method",
                f"Switch encryption to {method_labels[new_method]}?\n"
                "Your existing accounts will be re-encrypted in place.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            self.manager.switch_encryption_method(new_method, password=new_password)
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to switch encryption method:\n{e}")
            return

        self._update_encryption_badge()
        _show_info(
            self, "Encryption Switched",
            f"Encryption method switched to {method_labels[new_method]}.",
        )

    def _ask_backup_password(self, confirm: bool) -> str | None:
        label = "Backup password:"
        while True:
            password, accepted = QInputDialog.getText(
                self, "Accounts Backup", label, QLineEdit.EchoMode.Password
            )
            if not accepted:
                return None
            if confirm:
                again, accepted = QInputDialog.getText(
                    self, "Accounts Backup", "Repeat the password:", QLineEdit.EchoMode.Password
                )
                if not accepted:
                    return None
                if again != password:
                    QMessageBox.warning(self, "Password Mismatch", "Passwords do not match.")
                    continue
            return password

    def _on_choose_data_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Choose Data Folder", get_data_dir())
        if folder:
            self._switch_data_folder(folder)

    def _switch_data_folder(self, folder: str | None) -> None:
        editor = getattr(self, "_theme_editor", None)
        if editor is not None and not editor.confirm_discard():
            return
        try:
            set_preferred_data_dir(folder)
        except (OSError, ValueError) as exc:
            _show_error(self, "Could Not Set Data Folder", str(exc))
            return
        app = QApplication.instance()
        app.setProperty("restart_for_data_folder", True)
        app.exit(0)

    def _on_sett_export_accounts(self) -> None:
        if not self.manager.accounts:
            _show_error(self, "Export Accounts", "There are no saved accounts to export.")
            return
        path, _selected = QFileDialog.getSaveFileName(
            self, "Export Accounts", "RAM-accounts.rambak",
            "Account backup (*.rambak);;All files (*)",
        )
        if not path:
            return
        password = self._ask_backup_password(confirm=True)
        if password is None:
            return
        with self.manager._accounts_lock:
            accounts = dict(self.manager.accounts)
        result = account_backup.export_accounts(accounts, path, password)
        if not result:
            self._show_operation_error(result)
            return
        print(f"[INFO] Exported {result.data['count']} account(s) to {path}")
        _show_info(
            self, "Export Accounts",
            f"{result.message}\n\nKeep the file and its password safe. "
            "Anyone with both can sign in to these accounts.",
        )

    def _on_sett_import_accounts(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self, "Import Accounts", "",
            "Account backup (*.rambak);;All files (*)",
        )
        if not path:
            return
        password = self._ask_backup_password(confirm=False)
        if password is None:
            return
        reply = QMessageBox.question(
            self, "Import Accounts",
            "Replace accounts that already exist with the ones from the backup?\n\n"
            "Choose No to keep your current accounts and only add new ones.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Cancel:
            return
        result = account_backup.import_accounts(
            self.manager, path, password,
            overwrite=(reply == QMessageBox.StandardButton.Yes),
        )
        if not result:
            self._show_operation_error(result)
            return
        self._refresh_account_list()
        print(f"[INFO] Imported accounts from {path}: {result.message}")
        _show_info(self, "Import Accounts", result.message)

    def _on_sett_wipe_data(self):
        reply = QMessageBox.warning(
            self, "Wipe All Data",
            "This will permanently delete ALL saved accounts, settings,\n"
            "and cached data. This action CANNOT be undone.\n\n"
            "Are you absolutely sure?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            data_dir = get_data_dir()
            try:
                shutil.rmtree(data_dir, ignore_errors=True)
                QMessageBox.information(
                    self, "Done",
                    "All data wiped. The application will now close."
                )
                QApplication.quit()
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Wipe failed:\n{e}")

    def _on_sett_developer_mode(self, enabled: bool):
        self._sett_copycookie_chk.setEnabled(enabled)
        self._sett_ws_chk.setEnabled(enabled)
        self._update_ws_password_controls()
        if not enabled:
            self._sett_copycookie_chk.setChecked(False)
            self._sett_ws_chk.setChecked(False)
            actions.save_ui_setting("enable_copy_cookie", False)
            actions.save_ui_setting("websocket_enabled", False)
            self._stop_ws_server()

    def _on_sett_ws_changed(self, enabled: bool):
        self._update_ws_password_controls()
        if enabled:
            self._start_ws_server()
        else:
            self._stop_ws_server()

    def _update_ws_password_controls(self):
        if not hasattr(self, "_sett_ws_pw_chk"):
            return
        developer_enabled = bool(
            hasattr(self, "_sett_devmode_chk")
            and self._sett_devmode_chk.isChecked()
        )
        websocket_enabled = bool(
            hasattr(self, "_sett_ws_chk")
            and self._sett_ws_chk.isChecked()
        )
        controls_enabled = developer_enabled and websocket_enabled
        self._sett_ws_pw_chk.setEnabled(controls_enabled)
        password_enabled = controls_enabled and self._sett_ws_pw_chk.isChecked()
        if hasattr(self, "_sett_ws_password_edit"):
            self._sett_ws_password_edit.setEnabled(password_enabled)
        if hasattr(self, "_sett_ws_password_set_btn"):
            self._sett_ws_password_set_btn.setEnabled(password_enabled)

    def _on_sett_ws_password_required(self, enabled: bool):
        self._update_ws_password_controls()
        if enabled and not self._sett_ws_saved_password:
            self._sett_ws_password_edit.setFocus()

    def _on_sett_ws_password_save(self):
        password = self._sett_ws_password_edit.text()
        previous = self._sett_ws_saved_password
        if password == previous:
            return True
        if not password:
            self._sett_ws_password_edit.setText(previous)
            self._show_operation_error(OperationResult.failure(
                "WEBSOCKET_PASSWORD_REQUIRED",
                "WebSocket Password Required",
                "Enter a WebSocket password before clicking Set.",
            ))
            return False

        result = self.manager.set_secure_setting(
            "websocket_password",
            password,
        )

        if not result:
            self._sett_ws_password_edit.setText(previous)
            self._show_operation_error(result)
            return False

        self._sett_ws_saved_password = password
        return True

    def _start_ws_server(self) -> None:
        if self._ws_server:
            self._ws_server.start()

    def _stop_ws_server(self) -> None:
        if self._ws_server:
            self._ws_server.stop()


    _AR_ACTIVE_COLOR = '@RAM_SUCCESS@'
    _AR_INACTIVE_COLOR = '@RAM_ERROR@'

    def _ar_refresh_list(self):
        if self._ar_list is None:
            return

        cur = self._ar_selected_account()
        self._ar_list.clear()
        if not hasattr(self, "_ar_avatar_labels"):
            self._ar_avatar_labels: dict[str, QLabel] = {}
        self._ar_avatar_labels.clear()

        AV = avatars.AVATAR_SIZE
        ITEM_H = AV + 6

        if not self._ar_configs:
            empty = QListWidgetItem("No accounts monitored, Press Add Account.")
            theme_runtime.bind_foreground(empty, 'MUTED')
            empty.setFlags(empty.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self._ar_list.addItem(empty)
            return

        for account, cfg in self._ar_configs.items():
            worker = self._ar_workers.get(account)
            active = worker is not None and worker.is_alive()

            item = QListWidgetItem("")
            item.setSizeHint(QSize(0, ITEM_H))
            item.setData(Qt.ItemDataRole.UserRole, account)

            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(4, 0, 6, 0)
            row_lay.setSpacing(6)

            # Avatar
            av_lbl = QLabel()
            av_lbl.setFixedSize(AV, AV)
            av_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
            theme_runtime.bind_placeholder(av_lbl, AV)
            row_lay.addWidget(av_lbl)
            self._ar_avatar_labels[account] = av_lbl

            # Username
            name_lbl = QLabel(account)
            name_lbl.setObjectName("accountName")
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            row_lay.addWidget(name_lbl)

            # status
            sep = QLabel("|")
            sep.setObjectName("noteSep")
            sep.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            row_lay.addWidget(sep)

            status_str = "active"   if active else "inactive"
            status_color = self._AR_ACTIVE_COLOR if active else self._AR_INACTIVE_COLOR
            status_detail = self._ar_statuses.get(account, "")
            if status_detail == "INACTIVE":
                status_str, status_color = ('inactive', self._AR_INACTIVE_COLOR)
            elif active and status_detail.startswith("Waiting:"):
                status_str, status_color = ('waiting', theme_styles.NOTE)
            elif active and status_detail.startswith(("Launching", "Rejoining")):
                status_str, status_color = ('launching', theme_styles.NOTE)
            status_lbl = QLabel(status_str)
            if status_detail != "INACTIVE":
                status_lbl.setToolTip(status_detail)
            status_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter)
            theme_runtime.bind_style(status_lbl, f'color: {status_color}; font-size: 10px;')
            row_lay.addWidget(status_lbl)

            row_lay.addStretch(1)

            destination = (
                f"User: {cfg.get('target_user', '?')}"
                if cfg.get("join_mode") == "user"
                else f"Place: {cfg.get('place_id', '?')}"
            )
            pid_lbl = QLabel(destination)
            pid_lbl.setToolTip(destination)
            pid_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
            theme_runtime.bind_style(pid_lbl, f'color: {theme_styles.MUTED}; font-size: 10px;')
            row_lay.addWidget(pid_lbl)

            row.setFixedHeight(ITEM_H)
            self._ar_list.addItem(item)
            self._ar_list.setItemWidget(item, row)

        # Restore selection
        if cur:
            for i in range(self._ar_list.count()):
                it = self._ar_list.item(i)
                if it and it.data(Qt.ItemDataRole.UserRole) == cur:
                    self._ar_list.setCurrentItem(it)
                    break
        if self._ar_list.count() > 0 and not self._ar_list.currentItem():
            self._ar_list.setCurrentRow(0)

        self._ar_load_avatars_async()

    def _ar_load_avatars_async(self): # Load avatar for auto rejoin accounts
        ar_labels = getattr(self, "_ar_avatar_labels", {})
        for account in list(ar_labels.keys()):
            acc_data = self.manager.accounts.get(account, {})
            if not isinstance(acc_data, dict):
                continue
            user_id = str(acc_data.get("user_id") or "")
            if not user_id or user_id == "0":
                continue
            avatars.fetch_avatar_async(
                user_id, account,
                on_done=lambda u, b: self._bridge.avatar_ready.emit(u, b),
            )

    def _on_rejoin_status(self, account: str, status: str) -> None:
        self._ar_statuses[account] = status
        self._ar_refresh_list()

    def _ar_selected_account(self) -> str | None: # get selected account
        item = self._ar_list.currentItem() if self._ar_list else None
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _ar_start_worker(self, account: str) -> None: # start worker for an account
        if account in self._ar_workers and self._ar_workers[account].is_alive():
            return
        cfg = self._ar_configs.get(account)
        if not cfg:
            return
        self._ar_statuses[account] = "Launching..."
        worker = ar.AutoRejoinWorker(
            account, cfg, self.manager,
            on_status=lambda u, s: self._bridge.rejoin_status.emit(u, s),
        )
        self._ar_workers[account] = worker
        worker.start()

    def _ar_on_context_menu(self, pos): # Context menu for auto rejoin accounts
        # Start: start worker to monitor and auto-rejoin for this account
        # Stop: stop worker and auto-rejoin for this account
        # Edit: edit the account's auto-rejoin configuration
        # Remove: stop worker if active, remove account from auto-rejoin list and erase configuration
        item = self._ar_list.itemAt(pos)
        if item is None:
            return
        account = item.data(Qt.ItemDataRole.UserRole)
        if not account:
            return

        self._ar_list.setCurrentItem(item)
        worker = self._ar_workers.get(account)
        active = worker is not None and worker.is_alive()

        menu = QMenu(self)
        act_start = menu.addAction("Start") if not active else None
        act_stop = menu.addAction("Stop") if active else None
        act_edit = menu.addAction("Edit")
        menu.addSeparator()
        act_remove = menu.addAction("Remove")

        chosen = menu.exec(self._ar_list.mapToGlobal(pos))
        if act_start  and chosen == act_start:
            self._ar_on_start()
        elif act_stop  and chosen == act_stop:
            self._ar_on_stop()
        elif chosen == act_edit:
            self._ar_on_edit()
        elif chosen == act_remove:
            self._ar_on_remove()

    # Auto-Rejoin button slots
    def _ar_on_add(self):
        win = _AutoRejoinAddWindow(self.manager, self)
        if win.exec() == QDialog.DialogCode.Accepted:
            for account, cfg in win.result_configs.items():
                self._ar_configs[account] = cfg
            ar.save_configs(self._ar_configs)
            self._ar_refresh_list()

    def _ar_on_edit(self): # Edit config for the selected account
        account = self._ar_selected_account()
        if not account:
            _show_error(self, "No Selection", "Select an account to edit.")
            return
        cfg = self._ar_configs.get(account)
        if not cfg:
            return
        # pre fill the add/edit form with the existing config for this account
        win = _AutoRejoinAddWindow(self.manager, self, edit_account=account, edit_config=cfg)
        if win.exec() == QDialog.DialogCode.Accepted:
            for acc, config in win.result_configs.items():
                self._ar_configs[acc] = config
            ar.save_configs(self._ar_configs)
            self._ar_refresh_list()

    def _ar_on_start(self):
        account = self._ar_selected_account()
        if not account:
            _show_error(self, "No Selection", "Select an account to start.")
            return
        self._ar_start_worker(account)
        self._ar_show_launching_status(account)
        QTimer.singleShot(500, self._ar_refresh_list)

    def _ar_show_launching_status(self, account: str):
        for i in range(self._ar_list.count()):
            item = self._ar_list.item(i)
            if item and item.data(Qt.ItemDataRole.UserRole) == account:
                widget = self._ar_list.itemWidget(item)
                if widget:
                    # Find and update the status label
                    for child in widget.children():
                        if isinstance(child, QLabel):
                            style = child.styleSheet()
                            if "active" in style or "inactive" in style:
                                child.setText("launching")
                                theme_runtime.bind_style(child, f'color: {theme_styles.NOTE}; font-size: 10px;')
                                break
                break

    def _ar_on_stop(self):
        account = self._ar_selected_account()
        if not account:
            _show_error(self, "No Selection", "Select an account to stop.")
            return
        worker = self._ar_workers.pop(account, None)
        if worker:
            worker.stop()
        self._ar_refresh_list()

    def _ar_on_start_all(self):
        for account in list(self._ar_configs.keys()):
            self._ar_start_worker(account)
        for account in list(self._ar_configs.keys()):
            self._ar_show_launching_status(account)
        QTimer.singleShot(500, self._ar_refresh_list)

    def _ar_on_stop_all(self):
        for worker in list(self._ar_workers.values()):
            worker.stop()
        self._ar_workers.clear()
        self._ar_refresh_list()

    def nativeEvent(self, event_type, message):
        if window_grid_mod.is_hotkey_message(message):
            result = window_grid_mod.tile_roblox_windows()
            if not result:
                print(f"[Window Grid] {result.code}: {result.message}")
                if result.detail:
                    print(f"[Window Grid] {result.detail}")
            return True, 0
        return super().nativeEvent(event_type, message)

    def _setup_system_tray(self) -> None:
        if actions.load_ui_settings().get("hide_to_system_tray", False):
            result = self._enable_system_tray()
            if not result:
                self._set_tray_checkbox(False)
                actions.save_ui_setting("hide_to_system_tray", False)
                self._show_operation_error(result)

    def _set_tray_checkbox(self, enabled: bool) -> None:
        if not hasattr(self, "_sett_tray_chk"):
            return
        self._sett_tray_chk.blockSignals(True)
        self._sett_tray_chk.setChecked(enabled)
        self._sett_tray_chk.blockSignals(False)

    def _enable_system_tray(self) -> OperationResult:
        if self._tray_icon:
            self._tray_icon.show()
            QApplication.instance().setQuitOnLastWindowClosed(False)
            return OperationResult.success()

        if not QSystemTrayIcon.isSystemTrayAvailable():
            return OperationResult.failure(
                "SYSTEM_TRAY_UNAVAILABLE",
                "System Tray Unavailable",
                "Windows did not provide a system tray for Evanovar RAM.",
                detail="QSystemTrayIcon.isSystemTrayAvailable() returned false.",
            )

        try:
            icon = QIcon(self._icon_path) if self._icon_path else QApplication.windowIcon()
            if icon.isNull():
                return OperationResult.failure(
                    "SYSTEM_TRAY_SETUP_FAILED",
                    "System Tray Setup Failed",
                    "The application icon could not be loaded for the system tray.",
                    detail="No valid application icon was available.",
                )

            tray_icon = QSystemTrayIcon(icon, self)
            tray_icon.setToolTip("Evanovar's Roblox Account Manager")
            menu = QMenu(self)
            show_action = QAction("Show UI", self)
            exit_action = QAction("Exit", self)
            show_action.triggered.connect(self._show_from_tray)
            exit_action.triggered.connect(self._exit_from_tray)
            menu.addAction(show_action)
            menu.addSeparator()
            menu.addAction(exit_action)
            tray_icon.setContextMenu(menu)
            tray_icon.activated.connect(self._on_tray_activated)
            tray_icon.show()

            self._tray_icon = tray_icon
            self._tray_menu = menu
            QApplication.instance().setQuitOnLastWindowClosed(False)
            return OperationResult.success()
        except Exception as exc:
            print(f"[ERROR] Failed to create system tray icon: {exc}")
            return OperationResult.failure(
                "SYSTEM_TRAY_SETUP_FAILED",
                "System Tray Setup Failed",
                "The system tray icon could not be created.",
                detail=f"{type(exc).__name__}: {exc}",
            )

    def _disable_system_tray(self) -> None:
        tray_icon = self._tray_icon
        tray_menu = self._tray_menu
        self._tray_icon = None
        self._tray_menu = None
        if tray_icon:
            tray_icon.hide()
            tray_icon.setContextMenu(None)
            tray_icon.deleteLater()
        if tray_menu:
            tray_menu.deleteLater()
        app = QApplication.instance()
        if app:
            app.setQuitOnLastWindowClosed(True)

    def _on_sett_tray(self, enabled: bool) -> None:
        if enabled:
            result = self._enable_system_tray()
            if result:
                actions.save_ui_setting("hide_to_system_tray", True)
                return
            self._set_tray_checkbox(False)
            actions.save_ui_setting("hide_to_system_tray", False)
            self._show_operation_error(result)
            return

        actions.save_ui_setting("hide_to_system_tray", False)
        self._disable_system_tray()

    def _on_tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._show_from_tray()

    def _show_from_tray(self) -> None:
        try:
            self.show()
            if self._tray_restore_maximized:
                self.showMaximized()
            else:
                self.showNormal()
            self._restore_detached_pages_from_tray()
            self.raise_()
            self.activateWindow()
        except Exception as exc:
            print(f"[ERROR] Failed to restore UI from system tray: {exc}")
            _show_error(
                self,
                "System Tray Restore Failed",
                "The main window could not be restored from the system tray.\n\n"
                f"Error code: SYSTEM_TRAY_RESTORE_FAILED\n\n{exc}",
            )

    def _exit_from_tray(self) -> None:
        self._tray_exit_requested = True
        self.close()

    def _quit_for_update(self) -> None:
        self._tray_exit_requested = True
        if not self.close():
            return
        self._disable_system_tray()
        app = QApplication.instance()
        if app:
            app.quit()

    def _perform_shutdown_cleanup(self) -> None:
        self._save_window_size()
        diagnostics.set_console_wakeup(None)
        private_manager = getattr(self, '_private_server_manager', None)
        if private_manager is not None and isValid(private_manager):
            private_manager.close()
        if self._shutdown_cleanup_done:
            return
        self._shutdown_cleanup_done = True
        self._browser_home_stop.set()
        try:
            self._close_detached_pages()
        except Exception:
            pass

        try:
            self._unregister_window_grid_hotkey()
        except Exception:
            pass
        try:
            for worker in list(self._ar_workers.values()):
                worker.stop(join_timeout=1.0)
        except Exception:
            pass
        try:
            if self._cv_validator is not None:
                stopped = self._cv_validator.stop(join_timeout=2.0)
                if not stopped:
                    print("[WARNING] Cookie validator did not stop before UI shutdown.")
                self._cv_validator = None
        except Exception as exc:
            print(f"[WARNING] Failed to stop cookie validator: {exc}")
        # Stop WebSocket server
        try:
            if self._ws_server:
                self._ws_server.stop()
        except Exception:
            pass
        # Stop presence scanner
        try:
            self._stop_presence_scanner()
        except Exception:
            pass
        # Stop Roblox window renamer
        try:
            self._stop_rename_windows()
        except Exception:
            pass
        # Cleanup drag-drop filter
        try:
            if hasattr(self, "_drag_filter"):
                self._drag_filter.cleanup()
        except Exception:
            pass
        # Restore quarantined installers
        try:
            if actions.load_ui_settings().get("roblox_installer_fix", False):
                RobloxAPI.restore_installers()
        except Exception as e:
            print(f"[ERROR] Failed to restore installers: {e}")
        # Unlock the Roblox settings file only when this app owns the lock.
        try:
            profile_result = roblox_settings_mod.load_local_profile()
            profile = (profile_result.data or {}).get("profile", {})
            if profile_result and bool(profile.get("lock_owned", False)):
                unlock_result = roblox_settings_mod.unlock_framerate_cap()
                if not unlock_result:
                    print(
                        f"[ERROR] {unlock_result.code}: "
                        f"{unlock_result.message} {unlock_result.detail}"
                    )
                else:
                    profile["lock_owned"] = False
                    roblox_settings_mod.save_local_profile(profile)
        except Exception as e:
            print(f"[ERROR] Failed to unlock framerate cap file: {e}")
        try:
            self._stop_headless_manager()
        except Exception as e:
            print(f"[ERROR] Failed to restore Roblox windows: {e}")
        self._disable_system_tray()
        theme_manager = getattr(self, '_theme_manager', None)
        if theme_manager is not None:
            theme_manager.close()

    def closeEvent(self, event):
        self._save_window_size()
        hide_to_tray = actions.load_ui_settings().get(
            "hide_to_system_tray",
            False,
        )
        if hide_to_tray and not self._tray_exit_requested:
            self._tray_restore_maximized = self.isMaximized()
            event.ignore()
            self._hide_detached_pages_for_tray()
            self.hide()
            return

        editor = getattr(self, '_theme_editor', None)
        if editor is not None and not editor.confirm_discard():
            self._tray_exit_requested = False
            event.ignore()
            return
        self._perform_shutdown_cleanup()
        super().closeEvent(event)

    def _ar_on_remove(self):
        account = self._ar_selected_account()
        if not account:
            _show_error(self, "No Selection", "Select an account to remove.")
            return
        reply = QMessageBox.question(
            self, "Remove Auto-Rejoin",
            f"Remove auto-rejoin for '{account}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        worker = self._ar_workers.pop(account, None)
        if worker:
            worker.stop()
        self._ar_configs.pop(account, None)
        ar.save_configs(self._ar_configs)
        self._ar_refresh_list()

    def _build_right_panel(self) -> QFrame: # Right panel actions
        panel = QFrame()
        panel.setObjectName("rightPanel")
        panel.setFixedWidth(228)

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        title = QLabel("Actions")
        title.setObjectName("sectionTitle")
        lay.addWidget(title)

        # Current place label
        self._game_name_label = QLabel("")
        theme_runtime.bind_style(self._game_name_label, f'color: {theme_styles.MUTED}; font-size: 11px;')
        lay.addWidget(self._game_name_label)

        # Place ID
        place_lbl = QLabel("Place ID")
        theme_runtime.bind_style(place_lbl, f'color: {theme_styles.MUTED}; font-size: 11px;')
        place_header = QHBoxLayout()
        place_header.setSpacing(6)
        place_header.addWidget(place_lbl)
        place_header.addStretch(1)
        self._games_selector_btn = QPushButton()
        self._games_selector_btn.setObjectName("gamesSelectorButton")
        self._games_selector_btn.setFixedSize(18, 18)
        self._games_selector_btn.setFlat(True)
        theme_runtime.bind_icon(self._games_selector_btn, 'search', size=14)
        self._games_selector_btn.setToolTip("Games Selector")
        self._games_selector_btn.setAccessibleName("Open Games Selector")
        self._games_selector_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        theme_runtime.bind_style(self._games_selector_btn, """
            QPushButton { background: transparent; border: 0; padding: 0; }
            QPushButton:hover { background: transparent; }
            QPushButton:focus { background: transparent; border: 0; outline: none; }
            """)
        self._games_selector_btn.clicked.connect(self._open_games_selector)
        place_header.addWidget(self._games_selector_btn)
        lay.addLayout(place_header)

        self._place_id_edit = QComboBox()
        self._place_id_edit.setEditable(True)
        self._place_id_edit.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._place_id_edit.lineEdit().setPlaceholderText("e.g. 10449761463") # This game is fun
        _arrow_path = theme_styles.ARROW
        theme_runtime.bind_style(self._place_id_edit, f"""
            QComboBox {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px 6px; min-height: 24px; }}
            QComboBox::drop-down {{ border: 0; width: 0; }}
            QComboBox::down-arrow {{ image: none; width: 0; height: 0; }}
            """)
        self._place_id_edit.currentTextChanged.connect(self._on_place_id_changed)
        lay.addWidget(self._place_id_edit)

        # Private server
        priv_lbl = QLabel("Private Server Link (Optional)")
        theme_runtime.bind_style(priv_lbl, f'color: {theme_styles.MUTED}; font-size: 11px;')
        lay.addWidget(priv_lbl)

        self._private_server_edit = _ActionComboBox("Private Server Manager")
        self._private_server_edit.setEditable(True)
        self._private_server_edit.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._private_server_edit.lineEdit().setPlaceholderText("VIP Link or Link Code")
        theme_runtime.bind_style(self._private_server_edit, f"""
            QComboBox {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px 6px; min-height: 24px; }}
            QComboBox::drop-down {{ border: 0; width: 20px; }}
            QComboBox::down-arrow {{ image: url({_arrow_path}); width: 10px; height: 10px; }}
            """)
        self._private_server_edit.currentTextChanged.connect(self._on_private_server_changed)
        self._private_server_edit.action_requested.connect(self._open_private_server_manager)
        lay.addWidget(self._private_server_edit)

        join_btn = self._make_split_button("Join Place ID", "enter", primary=True)
        join_btn.clicked.connect(self._on_join_place)

        join_menu = join_btn.menu()
        join_menu.addAction("Join User", self._on_join_user)
        join_menu.addAction("Job ID", self._on_join_job_id)
        join_menu.addAction("Small Server", self._on_join_small_server)
        lay.addWidget(join_btn)

        recent_header = QHBoxLayout()
        recent_header.setContentsMargins(0, 0, 0, 0)
        recent_header.setSpacing(0)

        recent_lbl = QLabel("Recent games")
        theme_runtime.bind_style(recent_lbl, f'color: {theme_styles.MUTED}; font-size: 11px;')
        recent_header.addWidget(recent_lbl)
        recent_header.addStretch(1)

        _discord_path = os.path.join(get_data_dir(), "discordlogo.png")
        if not os.path.exists(_discord_path):
            _discord_path = get_resource_path("assets", "discordlogo.png")
        discord_btn = QPushButton()
        discord_btn.setObjectName("discordBtn")
        discord_btn.setFixedSize(18, 18)
        discord_btn.setToolTip("Join Discord server")
        discord_btn.setFlat(True)
        discord_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        theme_runtime.bind_style(discord_btn, 'QPushButton#discordBtn { background: transparent; border: 0; padding: 0; }QPushButton#discordBtn:hover { background: transparent; }')
        if os.path.exists(_discord_path):
            _dpix = QPixmap(_discord_path).scaled(
                16, 16,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            discord_btn.setIcon(QIcon(_dpix))
            discord_btn.setIconSize(QSize(16, 16))
        discord_btn.clicked.connect(
            lambda: webbrowser.open("https://discord.gg/SZaZU8zwZA")
        )
        recent_header.addWidget(discord_btn)

        lay.addLayout(recent_header)


        self._recent_list = QListWidget()
        self._recent_list.setFixedHeight(90)
        self._recent_list.itemDoubleClicked.connect(self._on_recent_game_double_click)
        self._recent_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._recent_list.customContextMenuRequested.connect(self._on_recent_game_context_menu)
        lay.addWidget(self._recent_list)

        # Quick action buttons
        for label, slot, icon_name in [
            ("Edit Note",           self._on_edit_note, "pencil"),
            ("Refresh List",        self._refresh_account_list, "refresh"),
        ]:
            btn = QPushButton(label)
            theme_runtime.bind_icon(btn, icon_name)
            theme_runtime.bind_style(btn, f'QPushButton {{ text-align: center; color: {theme_styles.TEXT}; }}')
            btn.clicked.connect(slot)
            lay.addWidget(btn)

        home_button = self._make_split_button("Launch Roblox Home", "home")
        home_button.clicked.connect(self._on_launch_home)
        home_button.menu().addAction("Launch Browser Home", self._on_launch_browser_home)
        lay.addWidget(home_button)

        lay.addStretch(1)
        return panel

    @staticmethod
    def _make_circular_pixmap(data: bytes, size: int = avatars.AVATAR_SIZE) -> QPixmap: # Avatar helpers
        src = QPixmap()
        src.loadFromData(data)
        if src.isNull():
            return QPixmap()
        src = src.scaled(
            size, size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        result = QPixmap(size, size)
        result.fill(Qt.GlobalColor.transparent)
        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addEllipse(0, 0, size, size)
        painter.setClipPath(path)
        painter.drawPixmap(0, 0, src)
        painter.end()
        return result

    def _make_placeholder_pixmap(self, size: int = avatars.AVATAR_SIZE) -> QPixmap:
        return theme_runtime.placeholder_pixmap(size)

    @staticmethod
    def _create_plus_badge() -> QLabel:
        badge = QLabel()
        badge.setObjectName("plusBadge")
        badge.setFixedSize(16, 16)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setPixmap(icons.pixmap("roblox_plus", "#FFFFFF", 14))
        badge.setToolTip("Roblox Plus")
        theme_runtime.bind_style(badge, 'background: transparent;')
        return badge

    @staticmethod
    def _create_invalid_badge(container: QWidget) -> QLabel:
        badge_size = 6
        ring = 1
        badge = QLabel(container)
        badge.setFixedSize(badge_size + ring * 2, badge_size + ring * 2)
        badge.move(0, 0)
        theme_runtime.bind_style(badge, f"""
            QLabel {{ background: @RAM_WARNING@; border-radius: {(badge_size + ring * 2) // 2}px; border: {ring}px solid {theme_styles.BG}; }}
            """)
        badge.setToolTip(
            "Cookie validation received repeated unauthorized responses.\n"
            "You can still try launching this account."
        )
        return badge

    def _open_private_server_manager(self):
        dialog = getattr(self, '_private_server_manager', None)
        if dialog is not None and isValid(dialog):
            dialog.showNormal()
            dialog.raise_()
            dialog.activateWindow()
            return
        dialog = _PrivateServerManagerDialog(self.manager, self._get_selected_username(), self)
        dialog.apply_server.connect(self._apply_private_server_fields)
        self._private_server_manager = dialog
        dialog.show()

    def _apply_private_server_fields(self, place_id, private_server):
        self._place_id_edit.setCurrentText(str(place_id or ''))
        self._private_server_edit.setCurrentText(str(private_server or ''))

    def _get_selected_username(self) -> str | None:
        item = self._account_list.currentItem()
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _get_selected_usernames(self) -> list[str]:
        items = self._account_list.selectedItems()
        names = []
        for it in items:
            u = it.data(Qt.ItemDataRole.UserRole)
            if u:  # skip group-header rows which have no UserRole data
                names.append(u)
        return names

    def _confirm_launch(self, action_label: str, accounts: list[str]) -> bool:
        if not actions.load_ui_settings().get("confirm_before_launch", False):
            return True
        if len(accounts) == 1:
            msg = f"Launch {action_label} for {accounts[0]}?"
        else:
            names_preview = ", ".join(accounts[:5])
            if len(accounts) > 5:
                names_preview += f" (+{len(accounts)-5} more)"
            msg = f"Launch {action_label} for {len(accounts)} accounts:\n{names_preview}"
        reply = QMessageBox.question(
            self, "Confirm Launch", msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _refresh_account_list(self): # Main account list population and refresh
        if hasattr(self, "_drag_filter"):
            self._drag_filter.abort()
        cur_item = self._account_list.currentItem()
        cur_username = cur_item.data(Qt.ItemDataRole.UserRole) if cur_item else None
        selected_usernames = {
            it.data(Qt.ItemDataRole.UserRole) for it in self._account_list.selectedItems()
        }
        scroll_value = self._account_list.verticalScrollBar().value()
        self._account_list.clear()
        self._avatar_labels.clear()
        self._presence_dots.clear()
        self._activity_widgets.clear()
        self._activity_labels.clear()
        self._invalid_badges.clear()
        self._account_avatar_containers.clear()
        self._account_name_labels.clear()
        self._plus_badges.clear()
        self._account_rows.clear()
        account_items = list(self.manager.accounts.items())
        activity_enabled = bool(
            actions.load_ui_settings().get("presence_indicator", False)
        )

        # Filter by groups
        if self._current_group is not None:
            assignments = groups.get_assignments()
            account_items = [
                (u, d) for u, d in account_items
                if assignments.get(u) == self._current_group
            ]

        search_query = getattr(self, "_account_query", "")
        if search_query:
            account_items = account_filter.filter_accounts(
                account_items, search_query, groups.get_assignments()
            )

        if not account_items:
            item = QListWidgetItem(
                "No accounts match your search."
                if search_query
                else "No accounts, use 'Add Account' to add one."
            )
            theme_runtime.bind_foreground(item, 'MUTED')
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self._account_list.addItem(item)
            self._rebuild_group_bar()
            return

        AV = avatars.AVATAR_SIZE
        ITEM_H = AV + 6

        for username, data in account_items:
            note = data.get("note", "") if isinstance(data, dict) else ""

            item = QListWidgetItem("")
            item.setSizeHint(QSize(0, ITEM_H))
            item.setData(Qt.ItemDataRole.UserRole, username)

            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(4, 0, 6, 0)
            row_lay.setSpacing(6)

            av_container = QWidget()
            av_container.setFixedSize(AV, AV)

            av_lbl = QLabel(av_container)
            av_lbl.setFixedSize(AV, AV)
            av_lbl.setAlignment(
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter
            )
            theme_runtime.bind_placeholder(av_lbl, AV)

            DOT_SIZE = 6
            RING = 1
            dot_lbl = QLabel(av_container)
            dot_lbl.setFixedSize(DOT_SIZE + RING * 2, DOT_SIZE + RING * 2)
            dot_lbl.move(AV - DOT_SIZE - RING, AV - DOT_SIZE - RING)
            theme_runtime.bind_style(dot_lbl, f"""
                QLabel {{ background: @RAM_SUCCESS@; border-radius: {(DOT_SIZE + RING * 2) // 2}px; border: {RING}px solid {theme_styles.BG}; }}
                """)
            is_online = username in self._online_usernames
            dot_lbl.setVisible(is_online)
            self._presence_dots[username] = dot_lbl

            row_lay.addWidget(av_container)
            self._avatar_labels[username] = av_lbl
            self._account_avatar_containers[username] = av_container

            flagged = self._cv_mod.is_flagged(data) if isinstance(data, dict) else False

            if flagged:
                bad_lbl = self._create_invalid_badge(av_container)
                self._invalid_badges[username] = bad_lbl

            name_lbl = QLabel(username)
            name_lbl.setObjectName("accountName")
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            if flagged:
                theme_runtime.bind_style(name_lbl, 'color: @RAM_WARNING@; font-style: italic;')
            name_lbl.setToolTip(self._cookie_status_tooltip(username, flagged))
            row_lay.addWidget(name_lbl)
            self._account_name_labels[username] = name_lbl

            plus_lbl = self._create_plus_badge()
            plus_lbl.setVisible(roblox_plus_mod.has_plus(data))
            row_lay.addWidget(plus_lbl)
            self._plus_badges[username] = plus_lbl

            if note: # Note display
                sep = QLabel("|")
                sep.setObjectName("noteSep")
                sep.setAlignment(Qt.AlignmentFlag.AlignVCenter)
                note_lbl = QLabel(note)
                note_lbl.setObjectName("noteText")
                note_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter)
                row_lay.addWidget(sep)
                row_lay.addWidget(note_lbl)

            if activity_enabled:
                activity_container = QWidget(row)
                activity_lay = QHBoxLayout(activity_container)
                activity_lay.setContentsMargins(0, 0, 0, 0)
                activity_lay.setSpacing(4)

                ram_sep = QLabel("|")
                ram_sep.setObjectName("performanceSep")
                ram_lbl = QLabel("0 MB")
                ram_lbl.setObjectName("ramUsage")
                ram_lbl.setAlignment(
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
                )

                cpu_sep = QLabel("|")
                cpu_sep.setObjectName("performanceSep")
                cpu_lbl = QLabel("0.0%")
                cpu_lbl.setObjectName("cpuUsage")
                cpu_lbl.setAlignment(
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
                )

                activity_lay.addWidget(ram_sep)
                activity_lay.addWidget(ram_lbl)
                activity_lay.addWidget(cpu_sep)
                activity_lay.addWidget(cpu_lbl)
                row_lay.addWidget(activity_container)
                self._activity_widgets[username] = activity_container
                self._activity_labels[username] = (ram_lbl, cpu_lbl)
                activity_container.setVisible(username in self._activity_snapshot)
            row_lay.addStretch(1)
            row.setFixedHeight(ITEM_H)

            if flagged:
                theme_runtime.bind_style(row, 'QWidget { background: rgba(200, 50, 50, 0.06); }')

            self._account_list.addItem(item)
            self._account_list.setItemWidget(item, row)
            self._account_rows[username] = row

        restored_current = False
        for i in range(self._account_list.count()):
            it = self._account_list.item(i)
            username = it.data(Qt.ItemDataRole.UserRole)
            if username in selected_usernames:
                it.setSelected(True)
            if username == cur_username:
                self._account_list.setCurrentItem(it)
                restored_current = True

        if not restored_current and self._account_list.count() > 0:
            self._account_list.setCurrentRow(0)

        # setCurrentItem/setCurrentRow above auto-scroll to keep the current
        # item visible - restore the scroll position the user actually had.
        self._account_list.verticalScrollBar().setValue(scroll_value)

        self._rebuild_group_bar()
        self._load_avatars_async()
        self._load_plus_async()
        self._update_activity_rows()


    def _rebuild_group_bar(self):
        if self._group_bar_lay is None:
            return

        while self._group_bar_lay.count():
            child = self._group_bar_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()

        # [All] group
        all_btn = QPushButton("All")
        all_btn.setObjectName("groupTab")
        all_btn.setCheckable(True)
        all_btn.setChecked(self._current_group is None)
        all_btn.clicked.connect(lambda: self._on_group_tab_clicked(None))
        self._group_bar_lay.addWidget(all_btn)

        for gname in groups.get_group_names():
            btn = QPushButton(gname)
            btn.setObjectName("groupTab")
            btn.setCheckable(True)
            btn.setChecked(self._current_group == gname)
            btn.clicked.connect(lambda _=False, n=gname: self._on_group_tab_clicked(n))
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, n=gname, b=btn: self._on_group_tab_context(pos, n, b)
            )
            self._group_bar_lay.addWidget(btn)

        # + button to add new group
        plus_btn = QPushButton("+")
        plus_btn.setObjectName("groupTab")
        plus_btn.setFixedWidth(24)
        plus_btn.setToolTip("Create new group")
        plus_btn.clicked.connect(self._on_add_group)
        self._group_bar_lay.addWidget(plus_btn)

        self._group_bar_lay.addStretch(1)

    def _on_group_tab_clicked(self, group_name: str | None):
        self._current_group = group_name
        self._rebuild_group_bar()
        self._refresh_account_list()

    def _on_group_tab_context(self, pos, group_name: str, btn: QPushButton):
        # Context menu for group tabs
        # Rename: change the group's name
        # Delete: remove the group, accounts become ungrouped
        menu = QMenu(self)
        act_rename = menu.addAction("Rename")
        act_delete = menu.addAction("Delete")
        chosen = menu.exec(btn.mapToGlobal(pos))
        if chosen == act_rename:
            self._on_rename_group(group_name)
        elif chosen == act_delete:
            self._on_delete_group(group_name)

    def _save_group_change(self, operation, *args):
        try:
            return operation(*args) is not False
        except OSError as exc:
            self._show_operation_error(OperationResult.failure(
                "GROUP_SAVE_FAILED", "Group Changes Could Not Be Saved",
                "Check that the application data folder is writable and try again.",
                detail=str(exc),
            ))
            return None

    def _on_add_group(self):
        name, ok = QInputDialog.getText(self, "New Group", "Group name:")
        if not ok or not name.strip():
            return
        saved = self._save_group_change(groups.create_group, name.strip())
        if saved is None:
            return
        if not saved:
            _show_error(self, "Error", f"Group '{name.strip()}' already exists.")
            return
        self._rebuild_group_bar()

    def _on_rename_group(self, old_name: str):
        new_name, ok = QInputDialog.getText(
            self, "Rename Group", "New name:", text=old_name
        )
        if not ok or not new_name.strip():
            return
        saved = self._save_group_change(groups.rename_group, old_name, new_name.strip())
        if saved is None:
            return
        if not saved:
            _show_error(self, "Error", "Could not rename, name may already exist.")
            return
        if self._current_group == old_name:
            self._current_group = new_name.strip()
        self._rebuild_group_bar()
        self._refresh_account_list()

    def _on_delete_group(self, name: str):
        reply = QMessageBox.question(
            self, "Delete Group",
            f"Delete group '{name}'?\nAccounts in this group will become ungrouped.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if not self._save_group_change(groups.delete_group, name):
            return
        if self._current_group == name:
            self._current_group = None
        self._rebuild_group_bar()
        self._refresh_account_list()

    def _on_assign_to_group(self, usernames, group_name: str):
        if isinstance(usernames, str):
            usernames = [usernames]
        for username in usernames:
            if not self._save_group_change(groups.set_account_group, username, group_name):
                break
        self._refresh_account_list()

    def _on_remove_from_group(self, usernames):
        if isinstance(usernames, str):
            usernames = [usernames]
        for username in usernames:
            if not self._save_group_change(groups.set_account_group, username, None):
                break
        self._refresh_account_list()

    def _load_avatars_async(self):
        avatars.sync_missing_avatar_cache(
            self.manager.accounts,
            on_avatar_ready=lambda u, b: self._bridge.avatar_ready.emit(u, b),
            on_complete=lambda: self.manager.save_accounts(),
        )

    def _load_plus_async(self):
        roblox_plus_mod.sync_plus_status(
            self.manager,
            on_done=lambda changed: self._bridge.plus_status_done.emit(changed),
        )

    def _on_plus_status_done(self, changed):
        for username in changed:
            badge = self._plus_badges.get(username)
            if badge is not None and isValid(badge):
                badge.setVisible(roblox_plus_mod.has_plus(self.manager.accounts.get(username)))

    def _on_avatar_ready(self, username: str, img_bytes: object):
        # Convert byte to circular pixmap
        try:
            pix = self._make_circular_pixmap(bytes(img_bytes), avatars.AVATAR_SIZE)
            if pix.isNull():
                return
            lbl = self._avatar_labels.get(username)
            if lbl is not None:
                lbl.setPixmap(pix)
            ar_lbl = getattr(self, "_ar_avatar_labels", {}).get(username)
            if ar_lbl is not None:
                ar_lbl.setPixmap(pix)
            # Feed avatar into drag floating label if user is being dragged
            df = getattr(self, "_drag_filter", None)
            if df and df._dragging and df._username == username:
                df.update_float_avatar(pix)
        except Exception:
            pass

    def _open_games_selector(self):
        dialog = _GamesSelectorDialog(self)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected_place_id:
                private_server = getattr(dialog, "selected_private_server", "")
                self._place_id_edit.setCurrentText(dialog.selected_place_id)
                self._private_server_edit.setCurrentText(private_server if isinstance(private_server, str) else "")
        finally:
            dialog.deleteLater()

    # Recent games
    def _on_sett_max_recent_games(self, value: int) -> None:
        actions.save_ui_setting("max_recent_games", value)
        self._refresh_recent_games()

    def _refresh_recent_games(self):
        self._recent_list.clear()
        for entry in actions.load_recent_games():
            pid = entry.get("place_id", "")
            name = entry.get("name", pid)
            private_server = entry.get("private_server", "")
            is_private = entry.get("private", bool(private_server))

            label = name if (name and name != pid) else pid

            if is_private:
                label = f"[P] {label}"

            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, {"place_id": pid, "private_server": private_server})
            self._recent_list.addItem(item)

    def _on_recent_game_context_menu(self, pos):
        item = self._recent_list.itemAt(pos)
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        place_id = data.get("place_id", "")
        private_server = data.get("private_server", "")
        if not place_id:
            return
        self._recent_list.setCurrentItem(item)
        menu = QMenu(self)
        delete_action = menu.addAction("Delete")
        chosen = menu.exec(self._recent_list.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if chosen != delete_action:
            return
        try:
            actions.remove_recent_game(place_id, private_server)
        except OSError as exc:
            _show_error(self, "Delete Recent Game", f"The recent game could not be deleted:\n{exc}")
            return
        self._refresh_recent_games()

    def _on_recent_game_double_click(self, item: QListWidgetItem):
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        pid = data.get("place_id", "")
        private_server = data.get("private_server", "")
        if pid:
            self._place_id_edit.setCurrentText(pid)
            self._private_server_edit.setCurrentText(private_server)

    def _update_encryption_badge(self):
        text, color = actions.get_encryption_status(self.manager)
        self._enc_label.setText(text)
        theme_runtime.bind_style(self._enc_label, f'color: {color};')

    def _on_place_id_changed(self, text: str):
        self._game_name_label.setText("")
        self._game_name_timer.start(350)

    def _on_private_server_changed(self, text: str):
        self._game_name_label.setText("")
        self._game_name_timer.start(350)

    def _schedule_game_name_fetch(self):
        self._game_name_timer.start(350)

    def _fetch_game_name_for(self, place_id: str):
        def _cb(name):
            if name:
                truncated = name if len(name) <= 28 else name[:26] + ".."
                display = f"Current: {truncated}"
            else:
                display = ""

            self._bridge.game_name_ready.emit(display) # emit to main thread

        actions.fetch_game_name_async(place_id, _cb)

    def _do_fetch_game_name(self):
        place_id = self._place_id_edit.currentText().strip()
        private = self._private_server_edit.currentText().strip()
        actions.save_ui_setting("last_place_id", place_id)
        actions.save_ui_setting("last_private_server", private)
        if place_id:
            if not place_id.isdigit():
                self._game_name_label.setText("")
                return
            self._fetch_game_name_for(place_id)
            return

        if not private:
            self._game_name_label.setText("")
            return

        # Place ID box is empty: resolve a place id from the Private Server
        # Link off the UI thread (the "now" share-link format needs a network call).
        usernames = self._get_selected_usernames()
        cookie = self.manager.accounts.get(usernames[0], {}).get("cookie", "") if usernames else ""

        def _resolve_worker():
            resolved_pid, _ = RobloxAPI.resolve_share_url(private, cookie=cookie)
            if resolved_pid and str(resolved_pid).isdigit():
                self._fetch_game_name_for(str(resolved_pid))
            else:
                self._bridge.game_name_ready.emit("")

        threading.Thread(target=_resolve_worker, daemon=True, name="resolve-current-place").start()

    def _on_add_account_browser(self):
        actions.add_account_browser(
            self.manager,
            on_done=self._on_add_done,
        )

    def _on_add_account_app(self):
        app_login_mod.add_account_app(self.manager, on_done=self._on_app_login_done)

    def _on_app_login_done(self, success: bool, result):
        if result.code != "APP_LOGIN_CLOSED":
            self._on_add_done(success, result)

    def _on_import_cookie(self):
        dlg = _ImportCookieDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.cookie_value:
            actions.import_cookie(
                self.manager,
                dlg.cookie_value,
                on_done=self._on_add_done,
            )

    def _on_import_userpass(self):
        dlg = _ImportUserPassDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.pairs:
            actions.import_user_pass(
                self.manager,
                dlg.pairs,
                on_done=self._on_add_done,
            )

    def _on_account_creator(self):
        dlg = _AccountCreatorDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            account_creator_mod.create_accounts(
                self.manager,
                dlg.amount,
                options=dlg.options,
                on_done=(
                    lambda success, message:
                    self._bridge.account_creator_done.emit(success, message)
                ),
            )

    def _on_account_creator_done(self, success: bool, message: str):
        if success:
            self._refresh_account_list()
            _show_info(self, "Account Creator", message)
        else:
            _show_error(self, "Account Creator", message)

    def _on_add_javascript(self):
        dlg = _AddJavascriptDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            actions.add_account_browser(
                self.manager,
                on_done=self._on_add_done,
                javascript=dlg.js_value,
            )

    def _on_add_done(self, success: bool, result):
        if isinstance(result, OperationResult):
            operation_result = result
        elif success:
            operation_result = OperationResult.success(str(result or ""))
        else:
            operation_result = OperationResult.failure(
                "ACCOUNT_ADD_FAILED",
                "Account Could Not Be Added",
                str(result or "The account could not be added."),
            )
        self._bridge.account_added.emit(operation_result)

    def _on_add_done_main(self, result):
        operation_result = ensure_result(
            result,
            failure_code="ACCOUNT_ADD_FAILED",
            failure_title="Account Could Not Be Added",
            failure_message="The account could not be added.",
        )
        if operation_result:
            # Auto-refresh the account list
            self._refresh_account_list()
            if operation_result.message:
                _show_info(self, "Account Added", operation_result.message)
        else:
            self._show_operation_error(operation_result)

    def _focus_account_search(self) -> None:
        self._account_search.setFocus()
        self._account_search.selectAll()

    def _apply_account_search(self) -> None:
        query = self._account_search.text().strip()
        if query == self._account_query:
            return
        self._account_query = query
        self._refresh_account_list()

    def _row_username(self, row: int) -> str | None:
        item = self._account_list.item(row)
        if item is None:
            return None
        username = item.data(Qt.ItemDataRole.UserRole)
        return username if username in self.manager.accounts else None

    def _on_account_reorder(self, from_rows, insert_before_row: int): # Reorder one or more accounts
        rows = [from_rows] if isinstance(from_rows, int) else list(from_rows)
        moved_names = [name for name in (self._row_username(r) for r in rows) if name]
        if not moved_names:
            return
        before = self._row_username(insert_before_row)
        visible = [
            name for name in (
                self._row_username(row) for row in range(self._account_list.count())
            ) if name
        ]

        with self.manager._accounts_lock:
            order = list(self.manager.accounts)
            new_order = account_order.move_accounts(order, moved_names, before, visible)
            if new_order == order:
                return
            self.manager.accounts = {
                name: self.manager.accounts[name] for name in new_order
            }

            try:
                self.manager.save_accounts()
            except Exception as e:
                print(f"[WARNING] Could not save account order: {e}")

        self._refresh_account_list()
        first = next(name for name in new_order if name in moved_names)
        if len(moved_names) == 1:
            print(f"[INFO] Moved '{first}' to position {new_order.index(first) + 1}.")
        else:
            print(f"[INFO] Moved {len(moved_names)} accounts to position {new_order.index(first) + 1}.")

    # Remove account
    def _on_remove_account(self):
        usernames = self._get_selected_usernames()
        if not usernames:
            _show_error(self, "No selection", "Please select an account to remove.")
            return
        if len(usernames) == 1:
            reply = QMessageBox.question(
                self, "Confirm Removal",
                f"Remove account '{usernames[0]}'? This cannot be undone.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                ok, msg = actions.remove_account(self.manager, usernames[0])
                if ok:
                    self._refresh_account_list()
                else:
                    _show_error(self, "Error", msg)
        else:
            reply = QMessageBox.question(
                self, "Confirm Removal",
                f"Remove {len(usernames)} accounts? This cannot be undone.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                for username in usernames:
                    ok, msg = actions.remove_account(self.manager, username)
                    if ok:
                        self._refresh_account_list()
                    else:
                        _show_error(self, "Error", msg)

    # Join Place ID
    def _on_join_place(self):
        usernames = self._get_selected_usernames()
        if not usernames:
            _show_error(self, "No selection", "Please select at least one account first.")
            return
        if not self._guard_invalid(usernames):
            return

        place_id = self._place_id_edit.currentText().strip()
        private = self._private_server_edit.currentText().strip()

        # Place ID is only required when there's no Private Server Link to
        # resolve a Place ID from - the Place ID inputbox is never rewritten.
        if not place_id and not private:
            _show_error(self, "Missing Place ID", "Enter a Place ID or a Private Server Link.")
            return

        if not self._confirm_launch("Join Place ID", usernames):
            return

        if place_id:
            # Place ID inputbox takes priority over any place id embedded in the link
            self._dispatch_join_place(usernames, place_id, private, place_id)
            return

        cookie = self.manager.accounts.get(usernames[0], {}).get("cookie", "")

        def _resolve_worker():
            resolved_pid, _ = RobloxAPI.resolve_share_url(private, cookie=cookie)
            self._bridge.join_place_resolved.emit({
                "usernames": usernames,
                "private": private,
                "effective_place_id": str(resolved_pid) if resolved_pid else "",
            })

        threading.Thread(target=_resolve_worker, daemon=True, name="resolve-join-place").start()

    def _on_join_place_resolved(self, payload: dict):
        effective_place_id = payload.get("effective_place_id", "")
        if not effective_place_id:
            _show_error(
                self, "Invalid Private Server",
                "Could not resolve a Place ID from the Private Server Link.",
            )
            return
        self._dispatch_join_place(
            payload["usernames"], "", payload["private"], effective_place_id,
        )

    def _dispatch_join_place(self, usernames: list[str], place_id: str, private: str, effective_place_id: str):
        if len(usernames) == 1:
            print(f"[INFO] Joining place {effective_place_id} for {usernames[0]}")
            actions.join_place(
                self.manager, usernames[0], place_id, private,
                on_done=self._emit_launch_done,
            )
        else:
            print(f"[INFO] Joining place {effective_place_id} for {len(usernames)} accounts")
            actions.join_place_all(
                self.manager, usernames, place_id, private,
                on_done=self._emit_launch_done,
            )

        # Fetch the game name fresh instead of trusting the "Current Place" label,
        # which is populated by an independent debounced fetch that may not have
        # finished yet (especially for share links, which need two network calls).
        def _save_recent_worker():
            name = actions.fetch_game_name(effective_place_id)
            actions.save_recent_game(effective_place_id, name, private)
            self._bridge.recent_game_saved.emit()

        threading.Thread(target=_save_recent_worker, daemon=True, name="save-recent-game").start()

    def _on_join_user(self):
        usernames = self._get_selected_usernames()
        if not usernames:
            _show_error(self, "No selection", "Please select at least one account.")
            return

        target_user, ok = QInputDialog.getText(self, "Join User", "Enter the target username to join:")
        if not ok or not target_user.strip():
            return

        if not self._guard_invalid(usernames):
            return

        if not self._confirm_launch("Join User", usernames):
            return

        actions.join_user(
            self.manager,
            usernames,
            target_user.strip(),
            on_done=self._emit_launch_done
        )

    def _on_join_job_id(self):
        usernames = self._get_selected_usernames()
        if not usernames:
            _show_error(self, "No selection", "Please select at least one account.")
            return

        place_id = self._place_id_edit.currentText().strip()
        if not place_id:
            _show_error(self, "Missing Info", "Please enter a Place ID first.")
            return

        job_id, ok = QInputDialog.getText(self, "Join by Job ID", "Enter the Job ID (Game ID):")
        if not ok or not job_id.strip():
            return

        if not self._guard_invalid(usernames):
            return

        if not self._confirm_launch("Join by Job ID", usernames):
            return

        actions.join_job_id(
            self.manager,
            usernames,
            place_id,
            job_id.strip(),
            on_done=self._emit_launch_done
        )

    def _on_join_small_server(self):
        usernames = self._get_selected_usernames()
        if not usernames:
            _show_error(self, "No selection", "Please select at least one account.")
            return

        place_id = self._place_id_edit.currentText().strip()
        if not place_id:
            _show_error(self, "Missing Info", "Please enter a Place ID first.")
            return

        if not self._guard_invalid(usernames):
            return

        if not self._confirm_launch("Join Small Server", usernames):
            return

        actions.join_small_server(
            self.manager,
            usernames,
            place_id,
            on_done=self._emit_launch_done
        )

    # Edit Note
    def _on_edit_note(self):
        usernames = self._get_selected_usernames()
        if not usernames:
            _show_error(self, "No selection", "Please select at least one account first.")
            return
        # Use first selected username as the dialog reference
        first = usernames[0]
        current = actions.get_note(self.manager, first) if len(usernames) == 1 else ""
        dlg = _EditNoteDialog(first if len(usernames) == 1 else f"{len(usernames)} accounts", current, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            for u in usernames:
                actions.set_note(self.manager, u, dlg.note_value)
            print(f"[INFO] Note updated for {len(usernames)} account(s)")
            self._refresh_account_list()

    # Launch Roblox Home
    def _on_launch_home(self):
        usernames = self._get_selected_usernames()
        if not usernames:
            _show_error(self, "No selection", "Please select an account first.")
            return
        if not self._guard_invalid(usernames):
            return
        if not self._confirm_launch("Launch Roblox Home", usernames):
            return
        if len(usernames) == 1:
            print(f"[INFO] Launching Roblox Home for {usernames[0]}")
            launch_accounts = usernames[0]
        else:
            print(
                f"[INFO] Launching Roblox Home for {len(usernames)} accounts"
            )
            launch_accounts = usernames
        actions.launch_home(
            self.manager, launch_accounts,
            on_done=self._emit_launch_done,
        )

    def _on_launch_browser_home(self):
        usernames = self._get_selected_usernames()
        if len(usernames) != 1:
            _show_error(self, "Select One Account", "Select one account to launch Roblox Home in a browser.")
            return
        if not self._guard_invalid(usernames) or not self._confirm_launch("Browser Home", usernames):
            return
        actions.launch_browser_home(
            self.manager, usernames[0], self._browser_home_stop, self._emit_launch_done,
        )

    def _on_kill_all_roblox(self):
        if not actions.is_roblox_running():
            _show_info(
                self,
                "Roblox Processes",
                "No Roblox processes were found.",
            )
            return

        reply = QMessageBox.question(
            self,
            "Kill Roblox Processes",
            "Close every running Roblox process?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        result = actions.kill_roblox()
        if result:
            _show_info(
                self,
                "Roblox Processes Closed",
                result.message,
            )
        else:
            self._show_operation_error(result)

    def _emit_launch_done(self, success: bool, result):
        if isinstance(result, OperationResult):
            operation_result = result
        elif success:
            operation_result = OperationResult.success(str(result or ""))
        else:
            operation_result = OperationResult.failure(
                "ROBLOX_LAUNCH_FAILED",
                "Roblox Could Not Start",
                str(result or "Roblox could not be launched."),
            )
        self._bridge.launch_done.emit(operation_result)

    def _on_launch_and_refresh(self, result):
        self._refresh_recent_games()
        operation_result = ensure_result(
            result,
            failure_code="ROBLOX_LAUNCH_FAILED",
            failure_title="Roblox Could Not Start",
            failure_message="Roblox could not be launched.",
        )
        if not operation_result:
            self._show_operation_error(operation_result)
            return
        # launch may have cleared a flag
        for username in list(self._invalid_badges):
            self._apply_cookie_status_to_row(username, self._is_account_invalid(username))

    def _operation_error_message_text(self, result: OperationResult) -> str:
        lines = [
            result.title or "Operation Failed",
            result.message or "The operation could not be completed.",
        ]
        if result.code:
            lines.append(f"Error code: {result.code}")
        if result.detail:
            lines.extend([
                "",
                "Technical details:",
                diagnostics.redact(result.detail),
            ])
        return "\n".join(lines)

    @staticmethod
    def _session_log_copy_text() -> str:
        diagnostics.flush_session_log()
        session_log = diagnostics.get_session_log_path()
        if not session_log:
            return "The session log is unavailable."
        try:
            with open(session_log, "r", encoding="utf-8") as handle:
                return handle.read()
        except Exception as exc:
            return (
                f"Failed to read the session log.\n"
                f"Path: {session_log}\n"
                f"Error: {type(exc).__name__}: {exc}"
            )

    def _show_operation_error(self, result: OperationResult) -> None:
        now = time.monotonic()
        key = f"{result.code}|{result.title}|{result.message}"
        if self._last_operation_error[0] == key and now - self._last_operation_error[1] < 3:
            return
        self._last_operation_error = (key, now)

        dlg = QMessageBox(self)
        dlg.setWindowTitle(result.title or "Operation Failed")
        dlg.setText(result.message or "The operation could not be completed.")
        information = []
        if result.code:
            information.append(f"Error code: {result.code}")
        if result.code == "UNEXPECTED_ERROR":
            information.append(
                f"Session log: {diagnostics.get_session_log_path()}"
            )
        if information:
            dlg.setInformativeText("\n".join(information))
        if result.detail:
            dlg.setDetailedText(diagnostics.redact(result.detail))
        dlg.setIcon(QMessageBox.Icon.Critical)
        dlg.setStandardButtons(QMessageBox.StandardButton.Ok)
        dlg.setDefaultButton(QMessageBox.StandardButton.Ok)
        ok_button = dlg.button(QMessageBox.StandardButton.Ok)
        if ok_button:
            dlg.setEscapeButton(ok_button)

        error_text = self._operation_error_message_text(result)
        copy_error_button = dlg.addButton(
            "Copy Error Message",
            QMessageBox.ButtonRole.ActionRole,
        )
        copy_error_button.clicked.disconnect()
        copy_error_button.clicked.connect(
            lambda: QApplication.clipboard().setText(error_text)
        )

        copy_log_button = dlg.addButton(
            "Copy Full Log",
            QMessageBox.ButtonRole.ActionRole,
        )
        copy_log_button.clicked.disconnect()
        copy_log_button.clicked.connect(
            lambda: QApplication.clipboard().setText(
                self._session_log_copy_text()
            )
        )
        theme_runtime.bind_style(dlg, f'QMessageBox {{ background: {theme_styles.BG}; color: {theme_styles.TEXT}; }}')
        dlg.exec()

    # Right-click context menu on account list
    def _on_account_context_menu(self, pos):
        item = self._account_list.itemAt(pos)
        if item is None:
            return
        username = item.data(Qt.ItemDataRole.UserRole)
        if not username:
            return

        if username not in self._get_selected_usernames():
            self._account_list.setCurrentItem(item)

        menu = QMenu(self)
        theme_runtime.bind_style(menu, f"""
            QMenu {{ background: {theme_styles.PANEL}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; font-size: 11px; }}
            QMenu::item:selected {{ background: {theme_styles.SELECT}; }}
            QMenu::item:disabled {{ color: {theme_styles.MUTED}; }}
            """)

        S = actions.load_ui_settings()
        multi_sel = self._get_selected_usernames()
        is_multi = len(multi_sel) > 1

        act_join = menu.addAction("Join Place ID")
        act_note = menu.addAction("Edit Note")
        act_check = menu.addAction("Check Cookies" if is_multi else "Check Cookie")
        auto_targets = multi_sel if is_multi else [username]
        auto_saved = headless_manager_mod.get_auto_hide(S)
        auto_on = all(name in auto_saved for name in auto_targets)
        act_auto_hide = menu.addAction("Auto Hide Window")
        act_auto_hide.setCheckable(True)
        act_auto_hide.setChecked(auto_on)
        menu.addSeparator()

        # Copy Contents submenu
        copy_menu = menu.addMenu("Copy Contents")
        theme_runtime.bind_style(copy_menu, f"""
            QMenu {{ background: {theme_styles.PANEL}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; font-size: 11px; }}
            QMenu::item:selected {{ background: {theme_styles.SELECT}; }}
            QMenu::item:disabled {{ color: {theme_styles.MUTED}; }}
            """)
        has_password = any(self.manager.accounts.get(name, {}).get("password") for name in auto_targets)
        act_copy_user = copy_menu.addAction("Copy Username")
        act_copy_pass = copy_menu.addAction("Copy Password")
        act_copy_pass.setEnabled(has_password)
        act_copy_up = copy_menu.addAction("Copy User:Pass")
        act_copy_up.setEnabled(has_password)
        copy_cookie_enabled = S.get("enable_copy_cookie", False)
        act_copy_cookie = copy_menu.addAction("Copy Cookie")
        act_copy_cookie.setEnabled(copy_cookie_enabled)

        menu.addSeparator()

        move_menu = menu.addMenu("Move to Group")
        theme_runtime.bind_style(move_menu, f"""
            QMenu {{ background: {theme_styles.PANEL}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; font-size: 11px; }}
            QMenu::item:selected {{ background: {theme_styles.SELECT}; }}
            """)
        group_list = groups.get_group_names()
        usernames = self._get_selected_usernames()

        if group_list:
            for gname in group_list:
                act_grp = move_menu.addAction(gname)
                act_grp.triggered.connect(
                    lambda _=False, users=list(usernames), g=gname:
                        self._on_assign_to_group(users, g)
                )
        move_menu.addSeparator()
        act_ungrp = move_menu.addAction("Remove from Group")
        usernames = self._get_selected_usernames()

        act_ungrp.triggered.connect(
            lambda _=False, users=list(usernames): self._on_remove_from_group(users)
        )

        menu.addSeparator()
        act_remove = menu.addAction("Remove Account")

        chosen = menu.exec(self._account_list.mapToGlobal(pos))
        if chosen == act_join:
            self._on_join_place()
        elif chosen == act_note:
            self._on_edit_note()
        elif chosen == act_check:
            self._on_check_cookies(multi_sel if is_multi else [username])
        elif chosen == act_auto_hide:
            self._set_headless_auto_hide(auto_targets, not auto_on)
        elif chosen == act_remove:
            self._on_remove_account()
        elif chosen in (act_copy_user, act_copy_pass, act_copy_up, act_copy_cookie):
            self._on_copy_contents(chosen, act_copy_user, act_copy_pass, act_copy_up, act_copy_cookie, username, is_multi, multi_sel)

    def _on_copy_contents(self, chosen, act_user, act_pass, act_up, act_cookie, username: str, is_multi: bool, multi_sel):
        def _get_data(u):
            d = self.manager.accounts.get(u, {})
            return {"username": u, "password": d.get("password", ""), "cookie": d.get("cookie", "")}
        targets = multi_sel if is_multi else [username]
        if chosen in (act_pass, act_up):
            targets = [u for u in targets if _get_data(u)["password"]]
        if chosen == act_user:
            field, fmt = "username", lambda d: d["username"]
        elif chosen == act_pass:
            field, fmt = "password", lambda d: d["password"]
        elif chosen == act_up:
            field, fmt = "user_pass", lambda d: d["username"] + ":" + d["password"]
        else:
            field, fmt = "cookie", lambda d: d["cookie"]
        lines = [fmt(_get_data(u)) for u in targets]
        if is_multi:
            filter_str = "Text Files (*.txt);;All Files (*)"
            default_name = "export_" + field + ".txt"
            path2, _ = QFileDialog.getSaveFileName(self, "Save Export", default_name, filter_str)
            if path2:
                try:
                    with open(path2, "w", encoding="utf-8") as fp:
                        fp.write("\n".join(lines))
                    print("[SUCCESS] Exported " + str(len(lines)) + " entries to " + os.path.basename(path2))
                    QMessageBox.information(self, "Export Done",
                        "Exported " + str(len(lines)) + " account(s) to:\n" + path2)
                except Exception as e:
                    print("[ERROR] Export failed: " + str(e))
        else:
            QApplication.clipboard().setText(lines[0] if lines else "")
            print("[INFO] Copied " + field + " for " + username + " to clipboard")

    def _drain_console_queue(self):
        q = getattr(self, "_console_queue", None)
        if not q:
            return
        widget = getattr(self, "_console_view", None)
        if widget is None:
            return
        batch: list[tuple[str, str | None]] = []
        for _ in range(50):
            try:
                batch.append(q.popleft())
            except IndexError:
                break
        if not batch:
            return
        cursor = widget.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        for text, color in batch:
            fmt = QTextCharFormat()
            if color:
                fmt.setForeground(QColor(color))
            else:
                fmt.clearForeground()
            cursor.setCharFormat(fmt)
            cursor.insertText(text + "\n")
        widget.setTextCursor(cursor)
        widget.ensureCursorVisible()
        if q:
            QTimer.singleShot(0, self._drain_console_queue)

    _DONATION_URL = "https://www.roblox.com/games/718090786/donation#!/store"
    _DONATION_USERNAME = "evedkdmdj"

    def _build_donations_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("settingsPanel")

        outer = QVBoxLayout(panel)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addStretch(1)

        card = QFrame()
        card.setObjectName("donationCard")
        theme_runtime.bind_style(card, f"""
            #donationCard {{ background: {theme_styles.PANEL}; border: 1px solid {theme_styles.LINE}; border-radius: 10px; }}
            """)
        card.setMaximumWidth(420)
        card.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Minimum,
        )

        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(32, 32, 32, 32)
        card_lay.setSpacing(18)
        card_lay.setAlignment(Qt.AlignmentFlag.AlignHCenter)


        title_lbl = QLabel("Support the Creator")
        title_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        theme_runtime.bind_style(title_lbl, f'font-size: 15px; font-weight: 700; color: {theme_styles.TEXT}; background: transparent;')
        card_lay.addWidget(title_lbl)

        desc_lbl = QLabel("Support the creator by donating via Robux!")
        desc_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        desc_lbl.setWordWrap(True)
        theme_runtime.bind_style(desc_lbl, f'font-size: 11px; color: {theme_styles.MUTED}; background: transparent;')
        card_lay.addWidget(desc_lbl)

        copy_btn = QPushButton("Copy Link")
        copy_btn.setFixedHeight(34)
        copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        theme_runtime.bind_style(copy_btn, f"""
            QPushButton {{ background: {theme_styles.FG_ACCENT}; color: {theme_styles.ON_ACCENT}; border: none; border-radius: 6px; font-size: 12px; font-weight: 600; }}
            QPushButton:hover {{ background: {theme_styles.ACCENT_HOVER}; }}
            QPushButton:pressed {{ background: {theme_styles.ACCENT_PRESSED}; }}
            """)

        def _copy_link():
            QApplication.clipboard().setText(self._DONATION_URL)
            copy_btn.setText("Copied!")
            QTimer.singleShot(2000, lambda: copy_btn.setText("Copy Link"))

        copy_btn.clicked.connect(_copy_link)
        card_lay.addWidget(copy_btn)

        h = QHBoxLayout()
        h.addStretch(1)
        h.addWidget(card)
        h.addStretch(1)
        outer.addLayout(h)

        outer.addStretch(1)
        return panel

    def _build_console_panel(self) -> QFrame: # Console panel
        panel = QFrame()
        panel.setObjectName("centerPanel")

        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        ttl = QLabel("Console")
        ttl.setObjectName("sectionTitle")
        hdr.addWidget(ttl)
        hdr.addStretch(1)
        lay.addLayout(hdr)

        self._console_view = QTextEdit()
        self._console_view.setReadOnly(True)
        self._console_view.document().setMaximumBlockCount(3000)
        theme_runtime.bind_style(self._console_view, f"""
            QTextEdit {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; font-family: Consolas, 'Courier New', monospace; font-size: 11px; padding: 4px;}}
            """)
        lay.addWidget(self._console_view, 1)

        _BTN_STYLE = (
            f'QPushButton {{  background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE};  color: {theme_styles.TEXT}; font-size: 11px; min-height: 26px; padding: 2px 8px;}}QPushButton:hover   {{ background: {theme_styles.SELECT}; }}QPushButton:pressed {{ background: {theme_styles.SELECT}; }}'
        )
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        btn_row.setContentsMargins(0, 0, 0, 0)

        copy_btn = QPushButton("Copy")
        theme_runtime.bind_style(copy_btn, _BTN_STYLE)
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(
            self._console_view.toPlainText()
        ))
        btn_row.addWidget(copy_btn)

        clr_btn = QPushButton("Clear")
        theme_runtime.bind_style(clr_btn, _BTN_STYLE)
        clr_btn.clicked.connect(self._console_view.clear)
        btn_row.addWidget(clr_btn)

        lay.addLayout(btn_row)

        return panel

# Dialogs


class _GamesSelectorBridge(QObject):
    loaded = Signal(int, object)
    thumbnail = Signal(int, str, object)
    favorites_loaded = Signal(int, object)
    favorite_thumbnail = Signal(int, str, object)


# item data role for a favorite's private server link
_PRIVATE_SERVER_ROLE = Qt.ItemDataRole.UserRole + 1


class _GameItemDelegate(QStyledItemDelegate):
    def __init__(self, dialog, view=None, images_attr="_images"):
        view = view if view is not None else dialog.games
        super().__init__(view)
        self._dialog = dialog
        self._images_attr = images_attr
        theme_runtime.bind_paint(view.viewport())

    def paint(self, painter, option, index):
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        background.text = ""
        background.icon = QIcon()
        option.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, background, painter, option.widget)
        game = index.data(Qt.ItemDataRole.UserRole)
        private_server = index.data(_PRIVATE_SERVER_ROLE)
        is_list = self._dialog.list_view.isChecked()
        image_rect = option.rect.adjusted(8, 8, -8, -8)
        image_rect.setWidth(72 if is_list else 128)
        image_rect.setHeight(image_rect.width())
        painter.save()
        painter.setClipRect(option.rect)
        painter.fillRect(image_rect, QColor(theme_runtime.color('INPUT')))
        pixmap = getattr(self._dialog, self._images_attr).get(game.universe_id)
        if pixmap is not None:
            painter.drawPixmap(image_rect, pixmap, pixmap.rect())
        else:
            placeholder = icons.pixmap("home", theme_runtime.color('MUTED'), 24)
            painter.drawPixmap(image_rect.center() - QPoint(12, 12), placeholder)
        font = QFont(option.font)
        if private_server:
            # private server badge on the thumbnail corner
            font.setPixelSize(9)
            font.setBold(True)
            painter.setFont(font)
            badge = painter.fontMetrics().boundingRect("PRIVATE").adjusted(-5, -2, 5, 2)
            badge.moveTopLeft(image_rect.topLeft() + QPoint(4, 4))
            painter.fillRect(badge, QColor(theme_runtime.color('ACCENT')))
            painter.setPen(QColor(theme_runtime.color('ON_ACCENT')))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, "PRIVATE")
        title_rect = option.rect.adjusted(92, 12, -8, -30) if is_list else option.rect.adjusted(8, 142, -8, -8)
        font.setPixelSize(12)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(theme_runtime.color('TEXT')))
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop |
                         Qt.TextFlag.TextWordWrap, game.title)
        if is_list:
            font.setPixelSize(10)
            font.setBold(False)
            painter.setFont(font)
            painter.setPen(QColor(theme_runtime.color('MUTED')))
            details = f"Place ID: {game.place_id}" + ("   Private server" if private_server else "")
            painter.drawText(option.rect.adjusted(92, 58, -8, -8), Qt.AlignmentFlag.AlignLeft |
                             Qt.AlignmentFlag.AlignTop, details)
        painter.restore()


class _AddFavoriteDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.place_id = ""
        self.private_server = ""
        self.setWindowTitle("Add Favorite Game")
        self.setFixedWidth(380)
        theme_runtime.bind_style(self, theme_styles.DIALOG)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(8)
        lay.addWidget(QLabel("Place ID"))
        self._place = QLineEdit()
        self._place.setPlaceholderText("e.g. 920587237")
        self._place.setMaxLength(20)
        lay.addWidget(self._place)
        lay.addWidget(QLabel("Private Server Link (Optional)"))
        self._private = QLineEdit()
        self._private.setPlaceholderText("VIP Link or Link Code")
        lay.addWidget(self._private)
        self._error = QLabel("")
        theme_runtime.bind_style(self._error, 'color: @RAM_WARNING@; font-size: 11px;')
        self._error.hide()
        lay.addWidget(self._error)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        add = QPushButton("Add Favorite")
        add.setDefault(True)
        add.clicked.connect(self._accept)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(add)
        buttons.addWidget(cancel)
        lay.addLayout(buttons)
        self._place.setFocus()

    def _accept(self):
        place_id = self._place.text().strip()
        if not favorites_mod.is_valid_place_id(place_id):
            self._error.setText("Enter a numeric Place ID.")
            self._error.show()
            self._place.setFocus()
            return
        self.place_id = place_id
        self.private_server = self._private.text().strip()
        self.accept()


class _GamesSelectorDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.selected_place_id = ""
        self.selected_private_server = ""
        self._generation = 0
        self._requests = []
        self._pages = []
        self._page_index = 0
        self._requested_page = 0
        self._query = ""
        self._loading = False
        self._closed = False
        self._items = {}
        self._images = {}
        self._fav_generation = 0
        self._fav_request = None
        self._fav_images = {}
        self._fav_games = []
        self._session_id = str(uuid.uuid4())
        self._bridge = _GamesSelectorBridge()
        self._bridge.loaded.connect(self._on_loaded, Qt.ConnectionType.QueuedConnection)
        self._bridge.thumbnail.connect(self._on_thumbnail, Qt.ConnectionType.QueuedConnection)
        self._bridge.favorites_loaded.connect(self._on_favorites_loaded, Qt.ConnectionType.QueuedConnection)
        self._bridge.favorite_thumbnail.connect(self._on_favorite_thumbnail, Qt.ConnectionType.QueuedConnection)
        self.setWindowTitle("Games Selector")
        if parent is not None:
            self.setWindowIcon(parent.windowIcon())
        self.resize(660, 580)
        self.setMinimumSize(440, 380)
        theme_runtime.bind_style(self, theme_styles.DIALOG + f"""
            QListWidget {{ background: {theme_styles.PANEL}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; }}
            QListWidget::item {{ border: 1px solid transparent; }}
            QListWidget::item:hover {{ background: {theme_styles.HOVER}; }}
            QListWidget::item:selected {{ background: {theme_styles.SELECT}; border-color: {theme_styles.FG_ACCENT}; }}
            QPushButton:disabled {{ color: {theme_styles.MUTED}; }}
            QPushButton:focus, QLineEdit:focus {{ border-color: {theme_styles.FG_ACCENT}; }}
            QTabWidget::pane {{ border: 0; }}
            QTabBar::tab {{ background: {theme_styles.INPUT}; color: {theme_styles.MUTED}; border: 1px solid {theme_styles.LINE}; border-bottom: none; min-width: 80px; min-height: 24px; padding: 2px 10px; }}
            QTabBar::tab:selected {{ background: {theme_styles.SELECT}; color: {theme_styles.TEXT}; }}
            """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        # browse tab
        browse = QWidget()
        browse_lay = QVBoxLayout(browse)
        browse_lay.setContentsMargins(0, 10, 0, 0)
        browse_lay.setSpacing(10)
        browse_lay.addWidget(QLabel("Search games"))
        search_row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search Roblox games...")
        self.search.setAccessibleName("Search Roblox games")
        self.search.setMaxLength(100)
        self.search.setClearButtonEnabled(True)
        self.search_button = QPushButton("Search")
        search_row.addWidget(self.search, 1)
        search_row.addWidget(self.search_button)
        browse_lay.addLayout(search_row)
        self.status = QLabel("Loading popular games...")
        self.status.setWordWrap(True)
        theme_runtime.bind_style(self.status, f'color: {theme_styles.MUTED};')
        browse_lay.addWidget(self.status)
        self.games = self._make_game_list("Game search results")
        self.games.setItemDelegate(_GameItemDelegate(self, self.games, "_images"))
        browse_lay.addWidget(self.games, 1)
        nav = QHBoxLayout()
        self.previous = QPushButton("Previous")
        self.next = QPushButton("Next")
        self.page_label = QLabel("Page 1")
        theme_runtime.bind_style(self.page_label, f'color: {theme_styles.MUTED};')
        nav.addWidget(self.previous)
        nav.addWidget(self.page_label)
        nav.addWidget(self.next)
        nav.addStretch(1)
        browse_lay.addLayout(nav)
        self.tabs.addTab(browse, "Browse")

        # favorites tab
        favorites_page = QWidget()
        fav_lay = QVBoxLayout(favorites_page)
        fav_lay.setContentsMargins(0, 10, 0, 0)
        fav_lay.setSpacing(10)
        fav_header = QHBoxLayout()
        self.favorites_status = QLabel("")
        self.favorites_status.setWordWrap(True)
        theme_runtime.bind_style(self.favorites_status, f'color: {theme_styles.MUTED};')
        fav_header.addWidget(self.favorites_status, 1)
        # same look as Add Account, a tool button so a mouse click does not leave a focus outline
        self.add_favorite_button = QToolButton()
        self.add_favorite_button.setText("Add Favorite Game")
        theme_runtime.bind_icon(self.add_favorite_button, "plus")
        self.add_favorite_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        theme_runtime.bind_style(self.add_favorite_button, f"""
            QToolButton {{
                background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE};
                min-height: 28px; font-size: 12px; font-weight: 400; padding: 3px 8px;
                color: {theme_styles.TEXT};
            }}
            QToolButton:hover {{ background: {theme_styles.SELECT}; }}
            QToolButton:pressed {{ background: {theme_styles.SELECT}; }}
            """)
        fav_header.addWidget(self.add_favorite_button)
        fav_lay.addLayout(fav_header)
        self.favorites = self._make_game_list("Favorite games")
        self.favorites.setItemDelegate(_GameItemDelegate(self, self.favorites, "_fav_images"))
        fav_lay.addWidget(self.favorites, 1)
        self.tabs.addTab(favorites_page, "Favorites")

        buttons = QHBoxLayout()
        self.list_view = QCheckBox("List View")
        buttons.addWidget(self.list_view)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        self.apply = QPushButton("Apply to Field")
        self.apply.setEnabled(False)
        theme_runtime.bind_style(self.apply, f'QPushButton {{ background: {theme_styles.SELECT}; font-weight: 600; }}')
        buttons.addWidget(self.apply)
        layout.addLayout(buttons)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(350)
        self._search_timer.timeout.connect(self._load_games)
        self.search.textChanged.connect(self._search_changed)
        self.search.returnPressed.connect(self._load_games)
        self.search_button.clicked.connect(lambda: self._load_games())
        self.previous.clicked.connect(lambda: self._go_to_page(self._page_index - 1))
        self.next.clicked.connect(lambda: self._go_to_page(self._page_index + 1))
        self.list_view.toggled.connect(self._render_page)
        self.list_view.toggled.connect(self._render_favorites)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.add_favorite_button.clicked.connect(self._on_add_favorite)
        for game_list in (self.games, self.favorites):
            game_list.itemSelectionChanged.connect(self._selection_changed)
            game_list.itemDoubleClicked.connect(self._apply_item)
            game_list.customContextMenuRequested.connect(
                lambda pos, view=game_list: self._on_game_context_menu(view, pos))
        self.apply.clicked.connect(self._apply)
        # Enter in the search box always searches rather than accepting a game.
        for button in (self.search_button, self.previous, self.next, close, self.apply):
            button.setAutoDefault(False)
        self._render_page()
        self._render_favorites_from_saved()
        self._update_navigation()
        self.search.setFocus()
        QTimer.singleShot(0, self, self._load_games)
        QTimer.singleShot(0, self, self._load_favorites)

    def _make_game_list(self, name):
        game_list = QListWidget()
        game_list.setAccessibleName(name)
        game_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        game_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        game_list.setSpacing(4)
        game_list.setMovement(QListWidget.Movement.Static)
        game_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        game_list.setUniformItemSizes(True)
        game_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        return game_list

    def _current_list(self):
        return self.favorites if self.tabs.currentIndex() == 1 else self.games

    def _on_tab_changed(self, index):
        # qt hands focus to the next widget when a tab hides it, which outlined the add button
        (self.favorites if index == 1 else self.search).setFocus()
        self._selection_changed()

    def _cancel_requests(self):
        self._generation += 1
        for request in self._requests:
            request.set()
        self._requests.clear()

    def _clear_results(self):
        self._cancel_requests()
        self._pages.clear()
        self._images.clear()
        self._page_index = 0
        self.games.clear()
        self._items.clear()
        self._selection_changed()

    def _search_changed(self):
        self._clear_results()
        self._loading = False
        self.search_button.setEnabled(True)
        self._update_navigation()
        self.status.setText("Searching..." if self.search.text().strip() else "Loading popular games...")
        self._search_timer.start()

    def _load_games(self):
        if self._closed:
            return
        self._search_timer.stop()
        self._clear_results()
        self._query = self.search.text().strip()
        self._request_page(0, "")

    def _update_navigation(self):
        available = len(self._pages)
        if self._pages and self._pages[-1]["next_page_token"]:
            available += 1
        self.previous.setEnabled(not self._loading and self._page_index > 0)
        self.next.setEnabled(not self._loading and self._page_index + 1 < available)
        self.page_label.setText(f"Page {self._page_index + 1}")

    def _go_to_page(self, index):
        if self._closed or self._loading or index < 0 or index == self._page_index:
            return
        if index < len(self._pages):
            self._cancel_requests()
            self._page_index = index
            self.games.clearSelection()
            self._render_page()
            self._update_navigation()
            self._show_result_status()
            generation, bridge = self._generation, self._bridge
            missing = [game for game in self._pages[index]["games"]
                       if game.universe_id not in self._images]
            self._requests.append(game_selector_mod.start_thumbnails(
                missing, lambda universe, image: bridge.thumbnail.emit(generation, universe, image)))
        elif index == len(self._pages) and self._pages and self._pages[-1]["next_page_token"]:
            self._cancel_requests()
            self._request_page(index, self._pages[-1]["next_page_token"])

    def _request_page(self, index, page_token):
        self._requested_page = index
        self._loading = True
        self.search_button.setEnabled(False)
        self.games.setEnabled(False)
        self._selection_changed()
        self._update_navigation()
        self.status.setText(f"Loading page {index + 1}..." if self._query else "Loading popular games...")
        generation = self._generation
        bridge = self._bridge
        self._requests.append(game_selector_mod.start_load(
            self._query, self._session_id, page_token,
            lambda result: bridge.loaded.emit(generation, result),
            lambda universe, image: bridge.thumbnail.emit(generation, universe, image),
        ))

    def _on_loaded(self, generation, result):
        if self._closed or generation != self._generation:
            return
        self._loading = False
        self.search_button.setEnabled(True)
        self.games.setEnabled(True)
        if not result:
            self.status.setText(result.message)
            self._update_navigation()
            self._selection_changed()
            return
        self._pages.append(result.data)
        self._pages.extend({"games": games, "next_page_token": ""}
                           for games in result.data.get("remaining_pages", []))
        self._page_index = self._requested_page
        self.games.clearSelection()
        self._render_page()
        self._update_navigation()
        self._show_result_status()

    def _apply_view_mode(self, game_list):
        is_list = self.list_view.isChecked()
        game_list.setViewMode(QListWidget.ViewMode.ListMode if is_list else QListWidget.ViewMode.IconMode)
        game_list.setWrapping(not is_list)
        game_list.setGridSize(QSize() if is_list else QSize(146, 190))
        game_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        game_list.verticalScrollBar().setSingleStep(40)
        return QSize(0, 88) if is_list else QSize(146, 190)

    def _add_game_item(self, game_list, game, private_server=""):
        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, game)
        item.setData(_PRIVATE_SERVER_ROLE, private_server)
        label = f"{game.title}, Place ID {game.place_id}" + (", private server" if private_server else "")
        item.setData(Qt.ItemDataRole.AccessibleTextRole, label)
        item.setToolTip(f"{game.title}\nPlace ID: {game.place_id}" + ("\nPrivate server" if private_server else ""))
        game_list.addItem(item)
        return item

    def _render_page(self):
        selected = self.games.selectedItems()
        selected_id = selected[0].data(Qt.ItemDataRole.UserRole).universe_id if selected else ""
        self.games.clear()
        self._items.clear()
        size = self._apply_view_mode(self.games)
        games = self._pages[self._page_index]["games"] if self._pages else []
        for game in games:
            item = self._add_game_item(self.games, game)
            item.setSizeHint(size)
            self._items[game.universe_id] = item
            if game.universe_id == selected_id:
                self.games.setCurrentItem(item)
        self._selection_changed()

    def _show_result_status(self):
        count = self.games.count()
        self.status.setText(
            f"{count} {'games found' if self._query else 'popular games'}. Select a game to apply its Place ID."
            if count else "No games found. Try a different search."
        )

    def _on_thumbnail(self, generation, universe_id, image):
        if self._closed or generation != self._generation:
            return
        item = self._items.get(universe_id)
        pixmap = QPixmap()
        if item is not None and pixmap.loadFromData(image):
            self._images[universe_id] = pixmap
            self.games.viewport().update(self.games.visualItemRect(item))

    # favorites

    def _render_favorites_from_saved(self):
        # show saved names straight away, roblox details fill in after
        self._fav_games = [
            (game_selector_mod.Game(
                str(entry.get("universe_id") or "") or f"place:{entry['place_id']}",
                str(entry["place_id"]), str(entry.get("name") or f"Place {entry['place_id']}"),
            ), str(entry.get("private_server", "") or ""))
            for entry in favorites_mod.load_favorites()
        ]
        self._render_favorites()

    def _render_favorites(self, select=None):
        selected = self.favorites.selectedItems()
        if select is None and selected:
            select = (selected[0].data(Qt.ItemDataRole.UserRole).place_id, selected[0].data(_PRIVATE_SERVER_ROLE))
        self.favorites.clear()
        size = self._apply_view_mode(self.favorites)
        for game, private_server in self._fav_games:
            item = self._add_game_item(self.favorites, game, private_server)
            item.setSizeHint(size)
            if select == (game.place_id, private_server):
                self.favorites.setCurrentItem(item)
        count = len(self._fav_games)
        self.favorites_status.setText(
            f"{count} favorite game{'s' if count != 1 else ''}." if count else
            "No favorites yet. Use Add Favorite Game, or right-click a game in Browse."
        )
        self._selection_changed()

    def _load_favorites(self, select=None):
        if self._closed:
            return
        self._render_favorites_from_saved()
        if select is not None:
            self._render_favorites(select)
        if self._fav_request is not None:
            self._fav_request.set()
        self._fav_generation += 1
        generation, bridge = self._fav_generation, self._bridge
        entries = favorites_mod.load_favorites()
        if not entries:
            self._fav_request = None
            return
        self._fav_request = game_selector_mod.start_favorites(
            entries,
            lambda games: bridge.favorites_loaded.emit(generation, (entries, games)),
            lambda universe, image: bridge.favorite_thumbnail.emit(generation, universe, image),
        )

    def _on_favorites_loaded(self, generation, payload):
        if self._closed or generation != self._fav_generation:
            return
        entries, games = payload
        resolved = []
        for entry, game in zip(entries, games):
            private_server = str(entry.get("private_server", "") or "")
            resolved.append((game, private_server))
            if not game.universe_id.startswith("place:"):
                favorites_mod.update_favorite_details(game.place_id, private_server, game.title, game.universe_id)
        self._fav_games = resolved
        self._render_favorites()

    def _on_favorite_thumbnail(self, generation, universe_id, image):
        if self._closed or generation != self._fav_generation:
            return
        pixmap = QPixmap()
        if pixmap.loadFromData(image):
            self._fav_images[universe_id] = pixmap
            self.favorites.viewport().update()

    def _on_add_favorite(self):
        dialog = _AddFavoriteDialog(self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            favorites_mod.add_favorite(dialog.place_id, "", dialog.private_server)
            print(f"[SUCCESS] Added favorite Place {dialog.place_id}")
            self.tabs.setCurrentIndex(1)
            self._load_favorites(select=(dialog.place_id, dialog.private_server))
        finally:
            dialog.deleteLater()

    def _on_game_context_menu(self, game_list, pos):
        item = game_list.itemAt(pos)
        if item is None:
            return
        game_list.setCurrentItem(item)
        game = item.data(Qt.ItemDataRole.UserRole)
        private_server = item.data(_PRIVATE_SERVER_ROLE) or ""
        menu = QMenu(self)
        act_copy = menu.addAction("Copy PlaceID")
        act_add = act_remove = None
        if game_list is self.favorites:
            act_remove = menu.addAction("Remove from Favorites")
        else:
            act_add = menu.addAction("Add to Favorites")
        chosen = self._exec_menu(menu, game_list.viewport().mapToGlobal(pos))
        if chosen is act_copy:
            QApplication.clipboard().setText(game.place_id)
        elif act_add is not None and chosen is act_add:
            favorites_mod.add_favorite(game.place_id, game.title, "", game.universe_id)
            if game.universe_id in self._images:
                self._fav_images[game.universe_id] = self._images[game.universe_id]
            print(f"[SUCCESS] Added favorite: {game.title} (Place {game.place_id})")
            self._load_favorites()
        elif act_remove is not None and chosen is act_remove:
            favorites_mod.remove_favorite(game.place_id, private_server)
            self._load_favorites()

    def _exec_menu(self, menu, global_pos):
        # separate so tests can pick an action without a blocking menu
        return menu.exec(global_pos)

    def _selection_changed(self, *_):
        game_list = self._current_list()
        busy = self._loading and game_list is self.games
        self.apply.setEnabled(not busy and bool(game_list.selectedItems()))

    def _apply(self):
        selected = self._current_list().selectedItems()
        if selected:
            self._apply_item(selected[0])

    def _apply_item(self, item):
        if self._closed or (self._loading and item.listWidget() is self.games):
            return
        self.selected_place_id = item.data(Qt.ItemDataRole.UserRole).place_id
        self.selected_private_server = item.data(_PRIVATE_SERVER_ROLE) or ""
        self.accept()

    def done(self, result):
        self._closed = True
        self._search_timer.stop()
        self._cancel_requests()
        if self._fav_request is not None:
            self._fav_request.set()
        super().done(result)


class _ImportCookieDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.cookie_value = ""
        self.setWindowTitle("Import Cookie")
        self.setFixedSize(480, 200)
        theme_runtime.bind_style(self, theme_styles.DIALOG)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        lay.addWidget(QLabel("Import Account from Cookie"))
        lay.addWidget(QLabel("Paste one or more .ROBLOSECURITY cookie(s) below:"))

        self._text = QTextEdit()
        self._text.setPlaceholderText("_|WARNING:-Cookie1 _|WARNING:-Cookie2")
        self._text.setFixedHeight(70)
        lay.addWidget(self._text)

        btn_row = QHBoxLayout()
        ok_btn = QPushButton("Import")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self._accept)
        cn_btn = QPushButton("Cancel")
        cn_btn.clicked.connect(self.reject)
        btn_row.addStretch(1)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cn_btn)
        lay.addLayout(btn_row)

    def _accept(self):
        self.cookie_value = self._text.toPlainText().strip()
        if self.cookie_value:
            self.accept()

class _AccountCreatorDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.amount = 1
        self.options: dict = {}
        self.setWindowTitle("Account Creator")
        self.setFixedSize(540, 320)
        theme_runtime.bind_style(self, theme_styles.DIALOG + f"""
            QTabWidget::pane {{ background: {theme_styles.PANEL}; border: 1px solid {theme_styles.LINE}; border-radius: 0; }}
            QTabBar::tab {{ background: {theme_styles.INPUT}; color: {theme_styles.MUTED}; border: 1px solid {theme_styles.LINE}; border-bottom: none; border-radius: 0; min-width: 80px; min-height: 24px; padding: 2px 10px; }}
            QTabBar::tab:selected {{ background: {theme_styles.SELECT}; color: {theme_styles.TEXT}; }}
            """)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        title = QLabel("Create Roblox Accounts")
        theme_runtime.bind_style(title, f'color: {theme_styles.TEXT}; font-size: 13px; font-weight: 700;')
        lay.addWidget(title)

        warning = QLabel(
            "CAPTCHAs must be completed manually. This program does not "
            "bypass Roblox CAPTCHA protection."
        )
        warning.setWordWrap(True)
        theme_runtime.bind_style(warning, f'color: {theme_styles.NOTE}; font-size: 10px;')
        lay.addWidget(warning)

        tabs = QTabWidget()

        basic_page = QWidget()
        basic_lay = QVBoxLayout(basic_page)
        basic_lay.setContentsMargins(12, 12, 12, 12)
        basic_lay.setSpacing(8)

        amount_row = QHBoxLayout()
        amount_label = QLabel("Amount of Accounts")
        amount_label.setToolTip(
            "Create between 1 and 100 accounts.\n"
            "No more than 5 browsers are open at the same time."
        )
        amount_row.addWidget(amount_label)
        amount_row.addStretch(1)
        self._amount_spin = QSpinBox()
        self._amount_spin.setRange(1, account_creator_mod.MAX_CREATOR_ACCOUNTS)
        self._amount_spin.setValue(1)
        self._amount_spin.setFixedWidth(70)
        self._amount_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        amount_row.addWidget(self._amount_spin)
        basic_lay.addLayout(amount_row)
        basic_lay.addStretch(1)
        tabs.addTab(basic_page, "Basic")

        advanced_page = QWidget()
        advanced_lay = QVBoxLayout(advanced_page)
        advanced_lay.setContentsMargins(12, 12, 12, 12)
        advanced_lay.setSpacing(8)

        advanced_desc = QLabel("Optionally add your own prefix and set one password for every created account. Max 14 characters.")
        advanced_desc.setWordWrap(True)
        advanced_desc.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        advanced_desc.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        theme_runtime.bind_style(advanced_desc, f'color: {theme_styles.MUTED}; font-size: 10px;')
        advanced_lay.addWidget(advanced_desc)

        self._enable_prefix_chk = QCheckBox("Enable Custom Prefix")
        self._enable_prefix_chk.setChecked(False)
        advanced_lay.addWidget(self._enable_prefix_chk)

        prefix_row = QHBoxLayout()
        prefix_label = QLabel("Custom Prefix")
        prefix_label.setFixedWidth(105)
        prefix_row.addWidget(prefix_label)
        self._username_prefix_edit = QLineEdit()
        self._username_prefix_edit.setPlaceholderText("Example: alts_")
        self._username_prefix_edit.setMaxLength(
            account_creator_mod.MAX_PREFIX_LENGTH
        )
        self._username_prefix_edit.setEnabled(False)
        prefix_row.addWidget(self._username_prefix_edit, 1)
        advanced_lay.addLayout(prefix_row)

        password_row = QHBoxLayout()
        password_label = QLabel("Set Password")
        password_label.setFixedWidth(105)
        password_row.addWidget(password_label)
        self._creator_password_edit = QLineEdit()
        self._creator_password_edit.setPlaceholderText(
            "Leave blank to generate a password for each account"
        )
        self._creator_password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        password_row.addWidget(self._creator_password_edit, 1)
        advanced_lay.addLayout(password_row)
        advanced_lay.addStretch(1)

        self._enable_prefix_chk.toggled.connect(
            self._username_prefix_edit.setEnabled
        )
        tabs.addTab(advanced_page, "Advanced")

        lay.addWidget(tabs, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        create_btn = QPushButton("Create Accounts")
        create_btn.setDefault(True)
        create_btn.clicked.connect(self._accept)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(create_btn)
        btn_row.addWidget(cancel_btn)
        lay.addLayout(btn_row)

    def _accept(self):
        enable_custom_prefix = self._enable_prefix_chk.isChecked()
        prefix = self._username_prefix_edit.text().strip()
        if (
            enable_custom_prefix
            and not account_creator_mod.is_valid_prefix(prefix)
        ):
            _show_error(
                self,
                "Invalid Prefix",
                "The prefix must only contain letters, numbers, and _. "
                "It cannot start with _.\n\n"
                "Roblox account creation was not launched.",
            )
            return

        password = self._creator_password_edit.text()
        if password and len(password) < 8:
            _show_error(
                self,
                "Invalid Password",
                "The custom password must contain at least 8 characters.",
            )
            return

        self.amount = self._amount_spin.value()
        self.options = {
            "enable_custom_prefix": enable_custom_prefix,
            "prefix": prefix,
            "password": password,
        }
        self.accept()


class _ImportUserPassDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.pairs: list[tuple[str, str]] = []
        self._row_widgets: list[tuple[QLineEdit, QLineEdit, QWidget]] = []
        self.setWindowTitle("Import User:Pass")
        self.setFixedSize(460, 380)
        theme_runtime.bind_style(self, theme_styles.DIALOG)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        lay.addWidget(QLabel("Import Accounts from Username:Password"))
        desc = QLabel("Enter one account per row, or import a .txt file of Username:Password lines.")
        desc.setWordWrap(True)
        theme_runtime.bind_style(desc, f'color: {theme_styles.MUTED}; font-size: 10px;')
        lay.addWidget(desc)

        self._rows_scroll = QScrollArea()
        self._rows_scroll.setWidgetResizable(True)
        self._rows_scroll.setFrameShape(QFrame.Shape.NoFrame)
        rows_widget = QWidget()
        self._rows_lay = QVBoxLayout(rows_widget)
        self._rows_lay.setContentsMargins(0, 0, 0, 0)
        self._rows_lay.setSpacing(6)
        self._rows_lay.addStretch(1)
        self._rows_scroll.setWidget(rows_widget)
        lay.addWidget(self._rows_scroll, 1)

        self._add_row()

        btn_row = QHBoxLayout()
        file_btn = QPushButton("Import from .txt")
        file_btn.clicked.connect(self._on_import_file)
        btn_row.addWidget(file_btn)
        btn_row.addStretch(1)
        ok_btn = QPushButton("Import")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self._accept)
        cn_btn = QPushButton("Cancel")
        cn_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cn_btn)
        lay.addLayout(btn_row)

    def _add_row(self, username: str = "", password: str = ""):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        user_edit = QLineEdit()
        user_edit.setPlaceholderText("Username")
        user_edit.setText(username)
        pass_edit = QLineEdit()
        pass_edit.setPlaceholderText("Password")
        pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        pass_edit.setText(password)

        row.addWidget(user_edit, 1)
        row.addWidget(pass_edit, 1)

        row_widget = QWidget()
        row_widget.setLayout(row)
        self._rows_lay.insertWidget(self._rows_lay.count() - 1, row_widget)
        self._row_widgets.append((user_edit, pass_edit, row_widget))
        user_edit.textChanged.connect(lambda text, ue=user_edit: self._on_row_username_typed(ue, text))

    def _remove_row(self, index: int):
        _, _, row_widget = self._row_widgets.pop(index)
        self._rows_lay.removeWidget(row_widget)
        row_widget.setParent(None)
        row_widget.deleteLater()

    def _on_row_username_typed(self, user_edit: QLineEdit, text: str):
        idx = next((i for i, (u, _, _) in enumerate(self._row_widgets) if u is user_edit), None)
        if idx is None:
            return
        is_last = idx == len(self._row_widgets) - 1

        if text.strip():
            if is_last:
                self._add_row()
        else:
            if not is_last and idx == len(self._row_widgets) - 2:
                last_user, last_pass, _ = self._row_widgets[-1]
                if not last_user.text().strip() and not last_pass.text().strip():
                    self._remove_row(len(self._row_widgets) - 1)

    def _on_import_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import User:Pass File", "", "Text Files (*.txt);;All Files (*)"
        )
        if not path:
            return
        pairs = actions.parse_user_pass_file(path)
        if not pairs:
            _show_error(self, "No accounts found", "No valid Username:Password lines were found in that file.")
            return
        for username, password in pairs:
            self._add_row(username, password)
        self._add_row()

    def _accept(self):
        pairs: list[tuple[str, str]] = []
        for user_edit, pass_edit, _ in self._row_widgets:
            username = user_edit.text().strip()
            password = pass_edit.text()
            if username and password:
                pairs.append((username, password))
        if not pairs:
            _show_error(self, "Missing Info", "Enter at least one Username:Password pair.")
            return
        self.pairs = pairs
        self.accept()


class _AddJavascriptDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.js_value = ""
        self.setWindowTitle("Add via Javascript")
        self.setFixedSize(480, 260)
        theme_runtime.bind_style(self, theme_styles.DIALOG)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        lay.addWidget(QLabel(
            "A browser will open for login.\n"
            "Optionally paste Javascript to execute after the page loads:"
        ))

        self._edit = QTextEdit()
        self._edit.setPlaceholderText("// optional JS\nconsole.log('hello');")
        lay.addWidget(self._edit, 1)

        btn_row = QHBoxLayout()
        ok_btn = QPushButton("Open Browser")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self._accept)
        cn_btn = QPushButton("Cancel")
        cn_btn.clicked.connect(self.reject)
        btn_row.addStretch(1)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cn_btn)
        lay.addLayout(btn_row)

    def _accept(self):
        self.js_value = self._edit.toPlainText()
        self.accept()


class _EditNoteDialog(QDialog):
    def __init__(self, username: str, current_note: str, parent):
        super().__init__(parent)
        self.note_value = current_note
        self.setWindowTitle(f"Edit Note - {username}")
        self.setFixedSize(380, 150)
        theme_runtime.bind_style(self, theme_styles.DIALOG)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        lay.addWidget(QLabel(f"Note for {username}:"))

        self._entry = QLineEdit(current_note)
        self._entry.setPlaceholderText("Enter a note…")
        lay.addWidget(self._entry)

        btn_row = QHBoxLayout()
        clr_btn = QPushButton("Clear")
        clr_btn.clicked.connect(self._entry.clear)
        ok_btn = QPushButton("Save")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self._accept)
        cn_btn = QPushButton("Cancel")
        cn_btn.clicked.connect(self.reject)
        btn_row.addWidget(clr_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cn_btn)
        lay.addLayout(btn_row)

    def _accept(self):
        self.note_value = self._entry.text()
        self.accept()


class _HeadlessAutoHideAddDialog(QDialog):
    def __init__(self, manager, auto_hide: set[str], parent=None):
        super().__init__(parent)
        self.manager = manager
        self.selected_accounts: list[str] = []
        self._auto_hide = {str(n).lower() for n in auto_hide}
        self._current_group: str | None = None

        self.setWindowTitle("Add Auto Hide Account")
        self.setMinimumSize(360, 420)
        self.resize(400, 520)
        theme_runtime.bind_style(self, theme_styles.DIALOG + f"""
            QListWidget {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; font-size: 11px; color: {theme_styles.TEXT}; }}
            QListWidget::item:selected {{ background: {theme_styles.SELECT}; }}
            QLabel#accountName {{ color: {theme_styles.TEXT}; font-size: 11px; }}
            QLabel#noteSep {{ color: @RAM_MUTED@; font-size: 11px; }}
            QLabel#noteText {{ color: {theme_styles.NOTE}; font-size: 11px; font-weight: 600; }}
            QPushButton#groupTab {{ background: transparent; border: 1px solid {theme_styles.LINE}; color: {theme_styles.MUTED}; font-size: 10px; padding: 2px 8px; min-height: 20px; }}
            QPushButton#groupTab:checked {{ background: {theme_styles.SELECT}; color: {theme_styles.TEXT}; }}
            QPushButton#groupTab:hover {{ background: {theme_styles.SELECT}; }}
            """)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        title = QLabel("Add Auto Hide Account")
        theme_runtime.bind_style(title, f'color: {theme_styles.TEXT}; font-size: 13px; font-weight: bold;')
        root.addWidget(title)
        hint = QLabel(
            "These accounts' Roblox windows are hidden every time they open.\n"
            "Ctrl / Shift to select multiple accounts."
        )
        theme_runtime.bind_style(hint, f'color: {theme_styles.MUTED}; font-size: 11px;')
        root.addWidget(hint)

        self._gscroll = QScrollArea()
        self._gscroll.setWidgetResizable(True)
        self._gscroll.setFixedHeight(28)
        self._gscroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        theme_runtime.bind_style(self._gscroll, 'background: transparent; border: none;')
        gbar = QWidget()
        theme_runtime.bind_style(gbar, 'background: transparent;')
        self._gbar_lay = QHBoxLayout(gbar)
        self._gbar_lay.setContentsMargins(0, 0, 0, 0)
        self._gbar_lay.setSpacing(4)
        self._gscroll.setWidget(gbar)
        root.addWidget(self._gscroll)

        self._acc_list = QListWidget()
        self._acc_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._acc_list.itemSelectionChanged.connect(self._update_add_button)
        self._acc_list.itemDoubleClicked.connect(lambda _item: self._on_add())
        root.addWidget(self._acc_list, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        footer.addWidget(cancel_btn)
        self._add_btn = QPushButton("Add to Auto Hide")
        self._add_btn.setDefault(True)
        theme_runtime.bind_style(self._add_btn, f"""
            QPushButton {{ background: {theme_styles.SELECT}; border: 1px solid {theme_styles.LINE}; min-height: 30px; font-weight: 700; text-align: center; color: {theme_styles.TEXT}; padding: 0 12px; }}
            QPushButton:hover {{ background: {theme_styles.HOVER}; }}
            QPushButton:pressed {{ background: {theme_styles.PRESSED}; }}
            QPushButton:disabled {{ color: {theme_styles.MUTED}; }}
            """)
        self._add_btn.clicked.connect(self._on_add)
        footer.addWidget(self._add_btn)
        root.addLayout(footer)

        self._rebuild_group_bar()
        self._populate_list()

    def _rebuild_group_bar(self) -> None:
        while self._gbar_lay.count():
            child = self._gbar_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        names = groups.get_group_names()
        self._gscroll.setVisible(bool(names))
        for gval, glabel in [(None, "All")] + [(g, g) for g in names]:
            btn = QPushButton(glabel)
            btn.setObjectName("groupTab")
            btn.setCheckable(True)
            btn.setChecked(self._current_group == gval)
            btn.clicked.connect(lambda _=False, g=gval: self._set_group(g))
            self._gbar_lay.addWidget(btn)
        self._gbar_lay.addStretch(1)

    def _set_group(self, group_name) -> None:
        self._current_group = group_name
        self._rebuild_group_bar()
        self._populate_list()

    def available_accounts(self) -> list[tuple[str, dict]]:
        # saved accounts not already on the Auto Hide list, in the account list order
        items = [
            (name, data) for name, data in list(self.manager.accounts.items())
            if name.lower() not in self._auto_hide
        ]
        if self._current_group is not None:
            items = [(u, d) for u, d in items if groups.get_account_group(u) == self._current_group]
        return items

    def _populate_list(self) -> None:
        self._acc_list.clear()
        AV = avatars.AVATAR_SIZE
        ITEM_H = AV + 6
        items = self.available_accounts()
        if not items:
            empty = QListWidgetItem(
                "Every account here already uses Auto Hide." if self.manager.accounts
                else "No saved accounts, add one on the Accounts page."
            )
            theme_runtime.bind_foreground(empty, 'MUTED')
            empty.setFlags(empty.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self._acc_list.addItem(empty)
        par = self.parent()
        for username, data in items:
            note = data.get("note", "") if isinstance(data, dict) else ""
            item = QListWidgetItem("")
            item.setSizeHint(QSize(0, ITEM_H))
            item.setData(Qt.ItemDataRole.UserRole, username)

            row = QWidget()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(4, 0, 6, 0)
            rl.setSpacing(6)
            av = QLabel()
            av.setFixedSize(AV, AV)
            av.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)
            src_lbl = getattr(par, "_avatar_labels", {}).get(username) if par is not None else None
            cached_pix = src_lbl.pixmap() if src_lbl is not None else None
            if cached_pix is not None and not cached_pix.isNull():
                av.setPixmap(cached_pix)
            else:
                theme_runtime.bind_placeholder(av, AV)
            rl.addWidget(av)

            name_lbl = QLabel(username)
            name_lbl.setObjectName("accountName")
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            rl.addWidget(name_lbl)
            if note:
                sep = QLabel("|")
                sep.setObjectName("noteSep")
                rl.addWidget(sep)
                note_lbl = QLabel(note)
                note_lbl.setObjectName("noteText")
                rl.addWidget(note_lbl)
            rl.addStretch(1)
            row.setFixedHeight(ITEM_H)
            self._acc_list.addItem(item)
            self._acc_list.setItemWidget(item, row)
        self._update_add_button()

    def _selected(self) -> list[str]:
        return [
            it.data(Qt.ItemDataRole.UserRole) for it in self._acc_list.selectedItems()
            if it.data(Qt.ItemDataRole.UserRole)
        ]

    def _update_add_button(self) -> None:
        count = len(self._selected())
        self._add_btn.setEnabled(count > 0)
        self._add_btn.setText(f"Add {count} to Auto Hide" if count > 1 else "Add to Auto Hide")

    def _on_add(self) -> None:
        self.selected_accounts = self._selected()
        if self.selected_accounts:
            self.accept()


class _AutoRejoinAddWindow(QDialog):
    # Panel for adding accounts to auto rejoin and edit accounts
    # Left side: List of accounts
    # Right side: config form
    def __init__(self, manager, parent=None, edit_account=None, edit_config=None):
        super().__init__(parent)
        self.manager = manager
        self.result_configs: dict = {}
        self._edit_mode = edit_account is not None
        self._edit_account = edit_account
        self._edit_config = edit_config or {}
        self._validation_rows: dict[str, tuple[QWidget, QLabel, QLabel]] = {}

        self.setWindowTitle("Edit Auto-Rejoin" if self._edit_mode else "Add Account to Auto-Rejoin")
        self.setMinimumSize(420 if self._edit_mode else 740, 480)
        self.resize(440 if self._edit_mode else 800, 600)
        theme_runtime.bind_style(self, theme_styles.DIALOG + f"""
            QListWidget {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; font-size: 11px; color: {theme_styles.TEXT}; }}
            QListWidget::item:selected {{ background: {theme_styles.SELECT}; }}
            QLabel#accountName {{ color: {theme_styles.TEXT}; font-size: 11px; }}
            QLabel#noteSep {{ color: @RAM_MUTED@; font-size: 11px; }}
            QLabel#noteText {{ color: {theme_styles.NOTE}; font-size: 11px; font-weight: 600; }}
            QPushButton#groupTab {{ background: transparent; border: 1px solid {theme_styles.LINE}; color: {theme_styles.MUTED}; font-size: 10px; padding: 2px 8px; min-height: 20px; }}
            QPushButton#groupTab:checked {{ background: {theme_styles.SELECT}; color: {theme_styles.TEXT}; }}
            QPushButton#groupTab:hover {{ background: {theme_styles.SELECT}; }}
            """)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(14)

        # Title bar row
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        lbl = QLabel("Edit Auto-Rejoin" if self._edit_mode else "Add Account to Auto-Rejoin")
        theme_runtime.bind_style(lbl, f'color: {theme_styles.TEXT}; font-size: 13px; font-weight: bold;')
        title_row.addWidget(lbl)
        title_row.addStretch(1)
        close_btn = QPushButton("\u2715")
        close_btn.setFixedSize(22, 22)
        theme_runtime.bind_style(close_btn, f"""
            QPushButton {{ background: transparent; border: none; color: {theme_styles.MUTED}; font-size: 13px; }}
            QPushButton:hover {{ color: {theme_styles.TEXT}; }}
            """)
        close_btn.clicked.connect(self.reject)
        title_row.addWidget(close_btn)
        root.addLayout(title_row)

        # Sub-title hint directly below the title
        self._hint_label = QLabel("Ctrl / Shift to select multiple accounts")
        theme_runtime.bind_style(self._hint_label, f'color: {theme_styles.MUTED}; font-size: 11px;')

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(16)

        # Left side
        self._left_widget = QWidget()
        left = QVBoxLayout(self._left_widget)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(8)
        accounts_title = QLabel("Accounts")
        theme_runtime.bind_style(accounts_title, f'color: {theme_styles.TEXT}; font-size: 12px; font-weight: 600;')
        left.addWidget(accounts_title)
        left.addWidget(self._hint_label)

        self._current_group: str | None = None

        # Group scroll bar
        self._gscroll = QScrollArea()
        self._gscroll.setWidgetResizable(True)
        self._gscroll.setFixedHeight(28)
        self._gscroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._gscroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        theme_runtime.bind_style(self._gscroll, 'background: transparent; border: none;')

        _gbar_widget = QWidget()
        theme_runtime.bind_style(_gbar_widget, 'background: transparent;')
        self._gbar_lay = QHBoxLayout(_gbar_widget)
        self._gbar_lay.setContentsMargins(0, 0, 0, 0)
        self._gbar_lay.setSpacing(4)
        self._gscroll.setWidget(_gbar_widget)
        left.addWidget(self._gscroll)

        self._acc_list = QListWidget()
        self._acc_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        left.addWidget(self._acc_list, 1)

        body.addWidget(self._left_widget, 1)

        # Right side
        form = QWidget()
        right = QVBoxLayout(form)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(10)
        right.setAlignment(Qt.AlignmentFlag.AlignTop)

        _LBL = f'color: {theme_styles.MUTED}; font-size: 11px;'

        def _muted_label(text: str) -> QLabel:
            # needs bind_style so the theme tokens get filled in
            label = QLabel(text)
            theme_runtime.bind_style(label, _LBL)
            return label

        _INP = (
            f'QLineEdit {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px 6px; min-height: 24px; font-size: 11px; }}'
        )
        _SPN = (
            f'QSpinBox {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px 6px; min-height: 24px; font-size: 11px; }}'
        )
        _CHK = (
            f'QCheckBox {{ color: {theme_styles.TEXT}; font-size: 11px; }}QCheckBox::indicator {{ width: 13px; height: 13px; }}'
        )

        # Account label for edit mode
        self._account_lbl = QLabel(f"Account: {edit_account}" if self._edit_mode else "")
        self._account_lbl.setWordWrap(True)
        theme_runtime.bind_style(self._account_lbl, f'color: {theme_styles.MUTED}; font-size: 11px;')
        self._account_lbl.setVisible(self._edit_mode)
        right.addWidget(self._account_lbl)

        cfg_hdr = QLabel("Destination")
        theme_runtime.bind_style(cfg_hdr, f'color: {theme_styles.TEXT}; font-size: 12px; font-weight: 600;')
        right.addWidget(cfg_hdr)
        self._join_mode = QComboBox()
        self._join_mode.addItem("Join a place", "place")
        self._join_mode.addItem("Join a user", "user")
        self._join_mode.setAccessibleName("Auto-Rejoin destination type")
        theme_runtime.bind_style(self._join_mode, f"""
            QComboBox {{ background: {theme_styles.INPUT}; border: 1px solid {theme_styles.LINE}; color: {theme_styles.TEXT}; padding: 4px 6px; min-height: 24px; font-size: 11px; }}
            """)
        right.addWidget(self._join_mode)

        self._place_fields = QWidget()
        place_fields = QVBoxLayout(self._place_fields)
        place_fields.setContentsMargins(0, 0, 0, 0)
        place_fields.setSpacing(6)
        place_label = _muted_label("Place ID")
        place_fields.addWidget(place_label)
        self._place = QLineEdit()
        self._place.setPlaceholderText("e.g. 8562822414")
        theme_runtime.bind_style(self._place, _INP)
        place_label.setBuddy(self._place)
        place_fields.addWidget(self._place)

        private_label = _muted_label("Private server link or code (optional)")
        place_fields.addWidget(private_label)
        self._ps = QLineEdit()
        self._ps.setPlaceholderText("optional")
        theme_runtime.bind_style(self._ps, _INP)
        private_label.setBuddy(self._ps)
        place_fields.addWidget(self._ps)

        job_label = _muted_label("Job ID (optional)")
        place_fields.addWidget(job_label)
        self._job = QLineEdit()
        self._job.setPlaceholderText("optional")
        theme_runtime.bind_style(self._job, _INP)
        job_label.setBuddy(self._job)
        place_fields.addWidget(self._job)
        right.addWidget(self._place_fields)

        self._user_fields = QWidget()
        user_fields = QVBoxLayout(self._user_fields)
        user_fields.setContentsMargins(0, 0, 0, 0)
        user_fields.setSpacing(6)
        user_label = _muted_label("Roblox username or user ID")
        user_fields.addWidget(user_label)
        self._target_user = QLineEdit()
        self._target_user.setMaxLength(20)
        self._target_user.setPlaceholderText("Username or user ID")
        theme_runtime.bind_style(self._target_user, _INP)
        user_label.setBuddy(self._target_user)
        user_fields.addWidget(self._target_user)
        right.addWidget(self._user_fields)

        divider = QFrame()
        divider.setFixedHeight(1)
        theme_runtime.bind_style(divider, f'background: {theme_styles.LINE}; border: none;')
        right.addWidget(divider)
        monitoring_title = QLabel("Monitoring")
        theme_runtime.bind_style(monitoring_title, f'color: {theme_styles.TEXT}; font-size: 12px; font-weight: 600;')
        right.addWidget(monitoring_title)

        row1 = QHBoxLayout()
        row1.setSpacing(12)
        interval_column = QVBoxLayout()
        interval_label = _muted_label("Check every")
        interval_column.addWidget(interval_label)
        self._interval = QSpinBox()
        self._interval.setRange(5, 300)
        self._interval.setValue(10)
        self._interval.setSingleStep(5)
        self._interval.setSuffix(" s")
        theme_runtime.bind_style(self._interval, _SPN)
        self._interval.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        interval_label.setBuddy(self._interval)
        interval_column.addWidget(self._interval)
        row1.addLayout(interval_column, 1)

        retries_column = QVBoxLayout()
        retries_label = _muted_label("Maximum retries")
        retries_column.addWidget(retries_label)
        self._retries = QSpinBox()
        self._retries.setRange(1, 50)
        self._retries.setValue(5)
        theme_runtime.bind_style(self._retries, _SPN)
        self._retries.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        retries_label.setBuddy(self._retries)
        retries_column.addWidget(self._retries)
        row1.addLayout(retries_column, 1)
        right.addLayout(row1)

        self._presence_chk = QCheckBox("Check account presence")
        self._presence_chk.setChecked(True)
        self._presence_chk.setToolTip("Check whether the account is still online in Roblox before launching.")
        theme_runtime.bind_style(self._presence_chk, _CHK)
        self._presence_chk.toggled.connect(self._update_presence_place_controls)
        right.addWidget(self._presence_chk)

        self._presence_place_chk = QCheckBox("Also check the joined game")
        self._presence_place_chk.setToolTip("Check whether the account is still in the game it last joined.")
        self._presence_place_chk.setChecked(True)
        theme_runtime.bind_style(self._presence_place_chk, _CHK)
        right.addWidget(self._presence_place_chk)
        self._update_presence_place_controls()

        self._internet_chk = QCheckBox("Check internet before launch")
        self._internet_chk.setChecked(False)
        theme_runtime.bind_style(self._internet_chk, _CHK)
        right.addWidget(self._internet_chk)

        self._temp_lock_chk = QCheckBox("Temporary lock after repeated launches")
        self._temp_lock_chk.setChecked(False)
        theme_runtime.bind_style(self._temp_lock_chk, _CHK)
        right.addWidget(self._temp_lock_chk)

        right.addStretch(1)

        self._join_mode.currentIndexChanged.connect(self._update_join_mode)
        self._update_join_mode()
        self._form_scroll = QScrollArea()
        self._form_scroll.setWidgetResizable(True)
        self._form_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        theme_runtime.bind_style(self._form_scroll, 'QScrollArea { background: transparent; border: none; }')
        self._form_scroll.setWidget(form)
        body.addWidget(self._form_scroll, 1)
        root.addLayout(body, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        footer.addWidget(cancel_btn)

        # Save changes if edit mode
        # Add account if add mode
        self._add_btn = QPushButton("Save Changes" if self._edit_mode else "Add Account")
        self._add_btn.setDefault(True)
        theme_runtime.bind_style(self._add_btn, f"""
            QPushButton {{ background: {theme_styles.SELECT}; border: 1px solid {theme_styles.LINE}; min-height: 30px; font-weight: 700; text-align: center; color: {theme_styles.TEXT}; }}
            QPushButton:hover {{ background: {theme_styles.HOVER}; }}
            QPushButton:pressed {{ background: {theme_styles.PRESSED}; }}
            """)
        self._add_btn.clicked.connect(self._on_add)
        footer.addWidget(self._add_btn)
        root.addLayout(footer)

        if self._edit_mode:
            self._apply_edit_mode()
        else:
            self._rebuild_group_bar()
            self._populate_list()

        bridge = getattr(parent, "_bridge", None)
        if bridge is not None:
            bridge.cookie_validated.connect(self._on_cookie_validated)
            self.finished.connect(
                lambda _result: bridge.cookie_validated.disconnect(self._on_cookie_validated)
            )

        self._resize_handle = _ResizeHandle(self)
        self._position_resize_handle()

    def _position_resize_handle(self) -> None:
        handle = getattr(self, "_resize_handle", None)
        if handle is not None:
            handle.move(self.width() - handle.width(), self.height() - handle.height())
            handle.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_resize_handle()

    def _apply_edit_mode(self):
        # Hide left panel for single account editing
        self._left_widget.hide()
        self._hint_label.hide()

        # Pre-fill config values for the account being edited
        cfg = self._edit_config
        self._place.setText(cfg.get("place_id", ""))
        self._ps.setText(cfg.get("private_server", ""))
        self._job.setText(cfg.get("job_id", ""))
        self._target_user.setText(str(cfg.get("target_user", "")))
        self._join_mode.setCurrentIndex(1 if cfg.get("join_mode") == "user" else 0)
        self._interval.setValue(int(cfg.get("check_interval", 10)))
        self._retries.setValue(int(cfg.get("max_retries", 5)))
        self._presence_chk.setChecked(bool(cfg.get("check_presence", True)))
        self._presence_place_chk.setChecked(bool(cfg.get("check_place_id", True)))
        self._update_presence_place_controls()
        self._internet_chk.setChecked(bool(cfg.get("check_internet", False)))
        self._temp_lock_chk.setChecked(bool(cfg.get("temp_lock_enabled", False)))

    def _update_presence_place_controls(self):
        self._presence_place_chk.setEnabled(self._presence_chk.isChecked())

    def _update_join_mode(self):
        join_user = self._join_mode.currentData() == "user"
        self._place_fields.setVisible(not join_user)
        self._user_fields.setVisible(join_user)

    def _rebuild_group_bar(self):
        while self._gbar_lay.count():
            child = self._gbar_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        for gval, glabel in [(None, "All")] + [(g, g) for g in groups.get_group_names()]:
            btn = QPushButton(glabel)
            btn.setObjectName("groupTab")
            btn.setCheckable(True)
            btn.setChecked(self._current_group == gval)
            btn.clicked.connect(lambda _=False, g=gval: self._set_group(g))
            self._gbar_lay.addWidget(btn)
        self._gbar_lay.addStretch(1)

    def _set_group(self, group_name):
        self._current_group = group_name
        self._rebuild_group_bar()
        self._populate_list()

    # Account list population
    def _populate_list(self):
        self._acc_list.clear()
        self._validation_rows.clear()
        AV = avatars.AVATAR_SIZE
        ITEM_H = AV + 6

        items = list(self.manager.accounts.items())
        if self._current_group is not None:
            items = [(u, d) for u, d in items if groups.get_account_group(u) == self._current_group]

        for username, data in items:
            note = data.get("note", "") if isinstance(data, dict) else ""
            item = QListWidgetItem("")
            item.setSizeHint(QSize(0, ITEM_H))
            item.setData(Qt.ItemDataRole.UserRole, username)

            row = QWidget()
            rl = QHBoxLayout(row)
            rl.setContentsMargins(4, 0, 6, 0)
            rl.setSpacing(6)

            # Avatar
            av_container = QWidget()
            av_container.setFixedSize(AV, AV)
            av = QLabel(av_container)
            av.setFixedSize(AV, AV)
            av.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter)

            # Use cached pixmap from main account list
            par = self.parent()
            cached_pix = None
            if par and hasattr(par, "_avatar_labels"):
                src_lbl = par._avatar_labels.get(username)
                if src_lbl:
                    cached_pix = src_lbl.pixmap()
            if cached_pix and not cached_pix.isNull():
                av.setPixmap(cached_pix)
            else:
                if par and hasattr(par, "_make_placeholder_pixmap"):
                    theme_runtime.bind_placeholder(av, AV)
            rl.addWidget(av_container)
            badge = AccountManagerUIQt._create_invalid_badge(av_container)

            name_lbl = QLabel(username)
            name_lbl.setObjectName("accountName")
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            rl.addWidget(name_lbl)

            if note:
                sep = QLabel("|")
                sep.setObjectName("noteSep")
                sep.setAlignment(Qt.AlignmentFlag.AlignVCenter)
                rl.addWidget(sep)
                note_lbl = QLabel(note)
                note_lbl.setObjectName("noteText")
                note_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter)
                rl.addWidget(note_lbl)

            rl.addStretch(1)
            row.setFixedHeight(ITEM_H)

            self._acc_list.addItem(item)
            self._acc_list.setItemWidget(item, row)
            self._validation_rows[username] = (row, name_lbl, badge)
            flagged = cookie_validator_mod.is_flagged(data) if isinstance(data, dict) else False
            self._apply_cookie_status_to_row(username, flagged)

    def _on_cookie_validated(self, username: str, status: str) -> None:
        self._apply_cookie_status_to_row(username, cookie_validator_mod.is_flagged(self.manager.accounts.get(username)))

    def _apply_cookie_status_to_row(self, username: str, flagged: bool) -> None:
        widgets = self._validation_rows.get(username)
        if widgets is None:
            return
        row, name_label, badge = widgets
        badge.setVisible(flagged)
        theme_runtime.bind_style(name_label, 'color: @RAM_WARNING@; font-style: italic;' if flagged else '')
        name_label.setToolTip(badge.toolTip() if flagged else "")
        theme_runtime.bind_style(row, 'QWidget { background: rgba(200, 50, 50, 0.06); }' if flagged else '')

    def _on_add(self):
        join_user = self._join_mode.currentData() == "user"
        target_user = self._target_user.text().strip()
        place_id = self._place.text().strip()
        if join_user and not re.fullmatch(r"[A-Za-z0-9_]{1,20}", target_user):
            QMessageBox.warning(self, "Invalid User", "Enter a Roblox username or user ID.")
            self._target_user.setFocus()
            return
        if join_user and target_user.isdigit() and int(target_user) <= 0:
            QMessageBox.warning(self, "Invalid User ID", "User ID must be a positive number.")
            self._target_user.setFocus()
            return
        if not join_user and not place_id:
            QMessageBox.warning(self, "Missing Place ID", "Enter a Place ID to monitor.")
            return
        if not join_user and (not place_id.isdigit() or int(place_id) <= 0):
            QMessageBox.critical(self, "Invalid Place ID", "Place ID must be a number.")
            return

        cfg = {
            "join_mode": "user" if join_user else "place",
            "target_user": target_user if join_user else "",
            "place_id": "" if join_user else place_id,
            "private_server": "" if join_user else self._ps.text().strip(),
            "job_id": "" if join_user else self._job.text().strip(),
            "check_interval": self._interval.value(),
            "max_retries": self._retries.value(),
            "check_presence": self._presence_chk.isChecked(),
            "check_place_id": self._presence_place_chk.isChecked(),
            "check_internet": self._internet_chk.isChecked(),
            "temp_lock_enabled": self._temp_lock_chk.isChecked(),
        }

        if self._edit_mode:
            self.result_configs[self._edit_account] = cfg
        else:
            # In add mode, require account selection
            selected = [
                self._acc_list.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self._acc_list.count())
                if self._acc_list.item(i).isSelected()
            ]
            if not selected:
                QMessageBox.warning(self, "No Selection", "Select at least one account from the list.")
                return
            for account in selected:
                self.result_configs[account] = cfg.copy()
        self.accept()

# Tiny message helpers
def _show_error(parent, title: str, msg: str):
    if not msg:
        return
    splash.dismiss()
    dlg = QMessageBox(parent)
    dlg.setWindowTitle(title)
    dlg.setText(msg)
    dlg.setIcon(QMessageBox.Icon.Critical)
    theme_runtime.bind_style(dlg, f'QMessageBox {{ background: {theme_styles.BG}; color: {theme_styles.TEXT}; }}')
    dlg.exec()


def _show_info(parent, title: str, msg: str):
    dlg = QMessageBox(parent)
    dlg.setWindowTitle(title)
    dlg.setText(msg)
    dlg.setIcon(QMessageBox.Icon.Information)
    theme_runtime.bind_style(dlg, f'QMessageBox {{ background: {theme_styles.BG}; color: {theme_styles.TEXT}; }}')
    dlg.exec()


# Palette
def apply_palette(app: QApplication) -> None:
    theme_runtime.palette(app)

class _PasswordDialog(QDialog):
    _WIPE_STYLE = f"""
        QPushButton {{ color: {theme_styles.ERROR}; border: 1px solid {theme_styles.ERROR}; }}
        QPushButton:hover, QPushButton:focus {{ background: @RAM_DANGER_SURFACE@; color: {theme_styles.ERROR}; }}
        """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.password_value = ""
        self.recovery_switch_profile: bool | None = None
        self.setWindowTitle("Password Required")
        theme_runtime.bind_style(self, theme_styles.DIALOG)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.MSWindowsFixedSizeDialogHint)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(10)

        lay.addWidget(QLabel("Enter your password to unlock:"))

        self._entry = QLineEdit()
        self._entry.setEchoMode(QLineEdit.EchoMode.Password)
        self._entry.setPlaceholderText("Password")
        self._entry.returnPressed.connect(self._on_accept)
        lay.addWidget(self._entry)
        self._password_error = QLabel()
        self._password_error.setWordWrap(True)
        theme_runtime.bind_style(self._password_error, f'color: {theme_styles.ERROR};')
        self._password_error.hide()
        lay.addWidget(self._password_error)
        self._entry.textEdited.connect(self._password_error.hide)

        forgot_btn = QPushButton("Forgot your password?")
        forgot_btn.setAutoDefault(False)
        forgot_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        theme_runtime.bind_style(forgot_btn, f"""
            QPushButton {{ background: transparent; border: 0; padding: 0;
                text-decoration: underline; color: {theme_styles.MUTED}; }}
            QPushButton:focus {{ border: 1px solid {theme_styles.MUTED}; }}
            """)
        forgot_btn.clicked.connect(self._show_password_help)
        lay.addWidget(forgot_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        ok_btn = QPushButton("Unlock")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self._on_accept)
        cn_btn = QPushButton("Cancel")
        cn_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cn_btn)
        lay.addLayout(btn_row)
        lay.setSizeConstraints(
            QVBoxLayout.SizeConstraint.SetDefaultConstraint,
            QVBoxLayout.SizeConstraint.SetFixedSize,
        )
        self.setFixedWidth(420)

    def _on_accept(self):
        self.password_value = self._entry.text()
        if not self.password_value:
            self.show_password_error("Enter your password to unlock RAM.")
            return
        self.accept()

    def show_password_error(self, message: str) -> None:
        self.password_value = ""
        self._entry.clear()
        self._password_error.setText(message)
        self._password_error.show()
        self._entry.setFocus()

    def _show_password_help(self) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Forgot your password?")
        dialog.setText("Unfortunately, there is no password recovery.")
        dialog.setInformativeText(
            "Choose another data folder to keep this profile intact, or wipe this profile "
            "to start over. Wiping permanently deletes its saved accounts and settings."
        )
        choose = dialog.addButton("Choose Data Folder", QMessageBox.ButtonRole.ActionRole)
        wipe = dialog.addButton("Wipe Data", QMessageBox.ButtonRole.DestructiveRole)
        theme_runtime.bind_style(wipe, self._WIPE_STYLE)
        dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        dialog.exec()
        if dialog.clickedButton() == choose:
            self._choose_recovery_folder()
        elif dialog.clickedButton() == wipe:
            self._wipe_locked_profile()

    def _choose_recovery_folder(self) -> None:
        current = Path(get_data_dir()).resolve()
        folder = QFileDialog.getExistingDirectory(self, "Choose Data Folder", str(current))
        if not folder:
            return
        try:
            if Path(folder).resolve() == current:
                raise ValueError("Choose a different data folder.")
            set_preferred_data_dir(folder)
        except (OSError, ValueError) as exc:
            _show_error(self, "Could Not Set Data Folder", str(exc))
            return
        self.recovery_switch_profile = True
        self.reject()

    def _wipe_locked_profile(self) -> None:
        folder = Path(get_data_dir()).resolve()
        confirm = QMessageBox(self)
        confirm.setIcon(QMessageBox.Icon.Warning)
        confirm.setWindowTitle("Permanently Wipe RAM Data?")
        confirm.setTextFormat(Qt.TextFormat.PlainText)
        confirm.setText(f"Permanently delete RAM's saved accounts, settings, and files in this folder?\n\n{folder}")
        wipe = confirm.addButton("Wipe Data", QMessageBox.ButtonRole.DestructiveRole)
        theme_runtime.bind_style(wipe, self._WIPE_STYLE)
        confirm.addButton(QMessageBox.StandardButton.Cancel)
        confirm.setDefaultButton(QMessageBox.StandardButton.Cancel)
        confirm.exec()
        if confirm.clickedButton() != wipe:
            return
        try:
            _wipe_password_profile(folder)
        except OSError as exc:
            _show_error(self, "Could Not Wipe Data", str(exc))
            return
        self.recovery_switch_profile = False
        self.reject()


def _wipe_password_profile(folder: Path) -> None:
    logs = folder / "logs"
    with diagnostics.release_session_log_for_wipe(str(logs)):
        if logs.is_symlink():
            logs.unlink()
        elif logs.is_junction():
            logs.rmdir()
        elif logs.is_dir():
            shutil.rmtree(logs)

    for name in (
        "saved_accounts.json", "saved_accounts.json.bak", "ui_settings.json",
        "groups.json", "favorites.json", "recent_games.json", "auto_rejoin.json",
        "RobloxSettings.json", "handle64.exe",
    ):
        path = folder / name
        path.unlink(missing_ok=True)
        path.with_name(name + ".corrupt").unlink(missing_ok=True)

    for name in ("themes", "avatar_cache", "Chromium", "crash_logs"):
        path = folder / name
        if path.is_symlink():
            path.unlink()
        elif path.is_junction():
            path.rmdir()
        elif path.is_dir():
            shutil.rmtree(path)

    (folder / "encryption_config.json.corrupt").unlink(missing_ok=True)
    (folder / "encryption_config.json").unlink(missing_ok=True)

def _show_account_recovery_warning(manager):
    source = manager.accounts_recovery_source
    if source:
        QMessageBox.warning(
            None,
            "Accounts Recovered",
            "The latest saved accounts could not be opened. Your previous "
            "saved copy was loaded instead. Recent changes may be missing.\n\n"
            f"Backup:\n{source}",
        )


def _restart_after_data_change(*, switch_profile: bool) -> int:
    command = [sys.executable]
    environment = os.environ.copy()
    if switch_profile:
        environment.pop(DATA_DIR_ENV, None)
    else:
        environment[DATA_DIR_ENV] = get_data_dir()
    if getattr(sys, "frozen", False):
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    else:
        command.append(os.path.abspath(sys.argv[0]))
    command.extend(sys.argv[1:])
    try:
        subprocess.Popen(command, env=environment)
    except OSError as exc:
        diagnostics.show_native_error("Could Not Restart RAM", f"Open RAM again to continue.\n\n{exc}")
        return 1
    return 0


def main(icon_path: str | None = None, *, smoke_test: bool = False) -> int:
    # QApplication MUST exist before any QWidget / QDialog is created.
    # Create it first, before setup_encryption() and before _PasswordDialog.
    diagnostics.set_startup_stage("creating QApplication")
    app = QApplication.instance() or QApplication(sys.argv)
    splash.status("Starting the interface", 0.2)
    app.setApplicationName("Roblox Account Manager")
    app.setFont(QFont("Segoe UI", 10))
    apply_palette(app)
    motion_filter = motion.install(app, theme_runtime.color('TEXT'), actions.load_ui_settings())
    if motion_filter is not None:
        theme_runtime.get_manager().changed.connect(
            lambda theme: motion_filter.set_tint(theme.colors['TEXT'])
        )
    diagnostics.set_startup_stage("QApplication ready")

    try:
        diagnostics.set_startup_stage("loading encryption settings")
        splash.status("Loading settings", 0.35)
        data_folder = get_data_dir()
        os.makedirs(data_folder, exist_ok=True)
        enc_cfg = EncryptionConfig(os.path.join(data_folder, "encryption_config.json"))

        password_required = (
            enc_cfg.is_encryption_enabled() and enc_cfg.get_encryption_method() == "password"
        )
    except Exception as exc:
        crash_path = diagnostics.report_exception(
            "Loading encryption settings",
            exc,
            fatal=True,
        )
        _show_error(
            None,
            "Encryption Settings Error",
            "The encryption settings could not be loaded.\n\n"
            f"Details were saved to:\n{crash_path}",
        )
        return 1

    try:
        diagnostics.set_startup_stage("initializing account manager")
        if password_required:
            splash.pause()
            dlg = _PasswordDialog()
            while True:
                result = dlg.exec()
                if dlg.recovery_switch_profile is not None:
                    splash.dismiss()
                    return _restart_after_data_change(switch_profile=dlg.recovery_switch_profile)
                if result != QDialog.DialogCode.Accepted:
                    splash.dismiss()
                    return 1
                try:
                    manager = RobloxAccountManager(password=dlg.password_value)
                except AccountPasswordError:
                    dlg.show_password_error("Incorrect password. Please try again.")
                else:
                    splash.status("Opening your accounts", 0.5)
                    splash.resume()
                    break
        else:
            splash.status("Opening your accounts", 0.5)
            manager = RobloxAccountManager(password=None)
    except AccountPasswordError as exc:
        print(f"[ERROR] ACCOUNT_PASSWORD_INVALID: {exc}")
        _show_error(
            None,
            "Invalid Password",
            "The password could not unlock the encrypted account data. "
            "Please try again.\n\n"
            "Error code: ACCOUNT_PASSWORD_INVALID",
        )
        return 1
    except PasswordRequiredError as exc:
        print(f"[ERROR] ACCOUNT_PASSWORD_REQUIRED: {exc}")
        _show_error(
            None,
            "Password Required",
            "A password is required to open the encrypted account data.\n\n"
            "Error code: ACCOUNT_PASSWORD_REQUIRED",
        )
        return 1
    except HardwareAccountDecryptionError as exc:
        crash_path = diagnostics.report_exception(
            "Opening hardware-encrypted account data",
            exc,
            fatal=True,
        )
        _show_error(
            None,
            "Hardware Encryption Error",
            "The hardware-encrypted account data could not be opened on "
            "this computer. The original file was not changed.\n\n"
            "Error code: ACCOUNT_HARDWARE_DECRYPTION_FAILED\n\n"
            f"Details were saved to:\n{crash_path}",
        )
        return 1
    except AccountDataError as exc:
        crash_path = diagnostics.report_exception(
            "Loading saved account data",
            exc,
            fatal=True,
        )
        _show_error(
            None,
            "Account Data Error",
            "The saved account data could not be loaded. The original "
            "file was not changed.\n\n"
            "Error code: ACCOUNT_DATA_INVALID\n\n"
            f"Details were saved to:\n{crash_path}",
        )
        return 1
    except Exception as exc:
        crash_path = diagnostics.report_exception(
            "Initializing account manager",
            exc,
            fatal=True,
        )
        _show_error(
            None,
            "Account Manager Could Not Start",
            "The account data could not be loaded.\n\n"
            f"Details were saved to:\n{crash_path}",
        )
        return 1

    _show_account_recovery_warning(manager)

    if not icon_path or not os.path.exists(icon_path):
        icon_path = os.path.join(get_data_dir(), "icon.ico")
        if not os.path.exists(icon_path):
            _alt = get_resource_path("assets", "icon.ico")
            icon_path = _alt if os.path.exists(_alt) else None

    if icon_path and os.path.exists(icon_path):
        try:
            app.setApplicationIcon(QIcon(icon_path))
            app.setWindowIcon(QIcon(icon_path))
        except Exception:
            pass

    try:
        diagnostics.set_startup_stage("creating main window")
        splash.status("Building the interface", 0.75)
        window = AccountManagerUIQt(manager, icon_path=icon_path)
        app.aboutToQuit.connect(window._perform_shutdown_cleanup)
    except Exception as exc:
        crash_path = diagnostics.report_exception(
            "Creating the main window",
            exc,
            fatal=True,
        )
        _show_error(
            None,
            "Evanovar RAM Could Not Start",
            "The main window could not be created.\n\n"
            f"Details were saved to:\n{crash_path}",
        )
        return 1

    if smoke_test:
        splash.dismiss()
        window.show()
        QTimer.singleShot(0, app.quit)
    else:
        splash.status("Ready", 1.0)
        splash.reveal(window, on_ready=window._restore_multi_roblox)
    diagnostics.mark_ui_ready()
    exit_code = app.exec()
    if app.property("restart_for_data_folder"):
        app.setProperty("restart_for_data_folder", False)
        return _restart_after_data_change(switch_profile=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
