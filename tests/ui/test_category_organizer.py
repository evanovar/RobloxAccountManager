import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from features import category_layout, settings_store
from utils import ui


class NavLayoutWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(settings_store, "_SETTINGS_PATH", str(Path(directory) / "ui_settings.json")))
        settings_store.invalidate()
        self.addCleanup(settings_store.invalidate)

    def make_window(self):
        manager = MagicMock()
        manager.accounts = {}
        manager.get_encryption_method.return_value = "none"
        manager.get_secure_setting.return_value = ""
        patches = [
            patch.object(ui.QTimer, "singleShot"),
            patch.object(ui.threading.Thread, "start"),
            patch.object(ui.AccountManagerUIQt, "_setup_system_tray"),
            patch.object(ui.EncryptionConfig, "is_setup_complete", return_value=True),
        ]
        for p in patches:
            self.enterContext(p)
        window = ui.AccountManagerUIQt(manager)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        return window

    def send(self, window, kind, button, target=None, dy=0):
        target = target or button
        local = QPoint(target.width() // 2, target.height() // 2 + dy)
        glob = QPointF(target.mapToGlobal(local))
        local_on_button = QPointF(button.mapFromGlobal(glob.toPoint()))
        buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
        event = QMouseEvent(kind, local_on_button, glob, Qt.MouseButton.LeftButton, buttons,
                            Qt.KeyboardModifier.NoModifier)
        return window._nav_drag.eventFilter(button, event)

    def nav_texts(self, window):
        lay = window._nav_btn_lay
        return [lay.itemAt(i).widget().text() for i in range(lay.count())]

    def test_dragging_the_open_category_moves_it_without_a_hold(self):
        window = self.make_window()
        btns = window._nav_btns_by_label
        accounts = btns["Accounts"]
        self.assertTrue(accounts.isChecked())
        self.send(window, QEvent.Type.MouseButtonPress, accounts)
        self.assertTrue(self.send(window, QEvent.Type.MouseMove, accounts, btns["Settings"], dy=-10))
        self.assertTrue(self.send(window, QEvent.Type.MouseButtonRelease, accounts, btns["Settings"], dy=-10))
        self.app.processEvents()
        expected = ["Auto-Rejoin", "Anti AFK", "Multi Roblox", "Headless Manager", "Accounts", "Settings", "Console"]
        self.assertEqual(self.nav_texts(window), expected)
        self.assertEqual(settings_store.get(category_layout.ORDER_SETTING), expected)

    def test_other_categories_need_the_hold_and_a_quick_move_stays_a_click(self):
        window = self.make_window()
        btns = window._nav_btns_by_label
        console = btns["Console"]
        self.send(window, QEvent.Type.MouseButtonPress, console)
        self.assertFalse(self.send(window, QEvent.Type.MouseMove, console, btns["Accounts"]))
        self.assertFalse(window._nav_drag._dragging)
        self.send(window, QEvent.Type.MouseButtonRelease, console, btns["Accounts"])

        self.assertGreater(ui._NavDragFilter.HOLD_MS, ui._DragDropFilter.HOLD_MS)
        self.send(window, QEvent.Type.MouseButtonPress, console)
        window._nav_drag._start_drag()
        self.send(window, QEvent.Type.MouseMove, console, btns["Accounts"], dy=-10)
        self.send(window, QEvent.Type.MouseButtonRelease, console, btns["Accounts"], dy=-10)
        self.app.processEvents()
        self.assertEqual(self.nav_texts(window)[0], "Console")

    def test_holding_still_then_releasing_opens_the_category(self):
        window = self.make_window()
        console = window._nav_btns_by_label["Console"]
        self.send(window, QEvent.Type.MouseButtonPress, console)
        window._nav_drag._start_drag()
        self.send(window, QEvent.Type.MouseButtonRelease, console)
        self.app.processEvents()
        self.assertTrue(console.isChecked())
        self.assertIs(window._page_stack.currentWidget(), window._page_hosts[5])
        self.assertEqual(self.nav_texts(window), list(category_layout.DEFAULT_ORDER))

    def test_set_to_default_restores_order_and_shows_everything(self):
        window = self.make_window()
        menu = ui.QMenu(window)
        self.assertFalse(window._add_nav_default_action(menu).isEnabled())
        window._set_nav_layout(["Console"] + list(category_layout.DEFAULT_ORDER[:-1]), {"Anti AFK"})
        menu = ui.QMenu(window)
        action = window._add_nav_default_action(menu)
        self.assertEqual(action.text(), "Set to Default")
        self.assertTrue(action.isEnabled())
        window._exec_nav_menu = lambda m, _pos: next(a for a in m.actions() if a.text() == "Set to Default")
        window._show_nav_panel_menu(window._nav_btns_by_label["Console"].mapToGlobal(QPoint()))
        self.app.processEvents()
        self.assertEqual(self.nav_texts(window), list(category_layout.DEFAULT_ORDER))
        self.assertTrue(window._nav_btns_by_label["Anti AFK"].isVisible())
        self.assertEqual(settings_store.get(category_layout.HIDDEN_SETTING), [])

    def test_saved_layout_orders_buttons_hides_and_leaves_a_hidden_page(self):
        manager = MagicMock()
        manager.accounts = {}
        manager.get_encryption_method.return_value = "none"
        manager.get_secure_setting.return_value = ""
        with patch.object(ui.QTimer, "singleShot"), \
                patch.object(ui.threading.Thread, "start"), \
                patch.object(ui.AccountManagerUIQt, "_setup_system_tray"), \
                patch.object(ui.EncryptionConfig, "is_setup_complete", return_value=True):
            window = ui.AccountManagerUIQt(manager)
            self.addCleanup(window.deleteLater)
            self.addCleanup(window.close)
            window.show()
            self.app.processEvents()
            self.assertNotIn("Donations", [b.text() for b in window._normal_nav_btns])

            order = ["Console"] + [n for n in category_layout.DEFAULT_ORDER if n != "Console"]
            window._set_nav_layout(order, {"Accounts"})
            self.app.processEvents()
            lay = window._nav_btn_lay
            self.assertEqual([lay.itemAt(i).widget().text() for i in range(lay.count())], order)
            self.assertFalse(window._nav_btns_by_label["Accounts"].isVisible())
            # Accounts was the open page, so the first visible category opens instead
            self.assertTrue(window._nav_btns_by_label["Console"].isChecked())
            self.assertIs(window._page_stack.currentWidget(), window._page_hosts[5])
            self.assertEqual(settings_store.get(category_layout.HIDDEN_SETTING), ["Accounts"])
            self.assertEqual(settings_store.get(category_layout.ORDER_SETTING), order)


if __name__ == "__main__":
    unittest.main()
