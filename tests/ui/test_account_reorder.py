import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QListWidget, QListWidgetItem

from utils import ui


def make_window(accounts, visible):
    QApplication.instance() or QApplication([])
    widget = QListWidget()
    for name in visible:
        item = QListWidgetItem(name)
        item.setData(Qt.ItemDataRole.UserRole, name)
        widget.addItem(item)
    manager = SimpleNamespace(
        accounts={name: {"username": name} for name in accounts},
        _accounts_lock=threading.RLock(),
        save_accounts=MagicMock(),
    )
    window = SimpleNamespace(
        _account_list=widget,
        manager=manager,
        _refresh_account_list=MagicMock(),
    )
    window._row_username = lambda row: ui.AccountManagerUIQt._row_username(window, row)
    return window, widget


def reorder(window, from_row, before_row):
    ui.AccountManagerUIQt._on_account_reorder(window, from_row, before_row)
    return list(window.manager.accounts)


class AccountReorderTests(unittest.TestCase):
    def test_full_list_reorders_by_row(self):
        window, _ = make_window(["a", "b", "c", "d"], ["a", "b", "c", "d"])
        self.assertEqual(reorder(window, 3, 1), ["a", "d", "b", "c"])
        window.manager.save_accounts.assert_called_once()
        window._refresh_account_list.assert_called_once()

    def test_group_view_moves_the_dragged_account_not_the_account_at_the_same_row(self):
        window, _ = make_window(["a", "b", "c", "d", "e"], ["b", "d", "e"])
        self.assertEqual(reorder(window, 2, 0), ["a", "e", "b", "c", "d"])

    def test_dropping_at_the_end_of_a_group_view_stays_after_the_last_visible_account(self):
        window, widget = make_window(["a", "b", "c", "d", "e"], ["b", "d"])
        self.assertEqual(reorder(window, 0, widget.count()), ["a", "c", "d", "b", "e"])

    def test_dropping_on_the_same_place_saves_nothing(self):
        window, _ = make_window(["a", "b", "c"], ["a", "b", "c"])
        self.assertEqual(reorder(window, 1, 2), ["a", "b", "c"])
        window.manager.save_accounts.assert_not_called()
        window._refresh_account_list.assert_not_called()

    def test_placeholder_rows_are_ignored(self):
        window, widget = make_window(["a"], ["a"])
        widget.addItem("No accounts, use 'Add Account' to add one.")
        self.assertEqual(reorder(window, 1, 0), ["a"])
        window.manager.save_accounts.assert_not_called()

    def test_a_failed_save_still_refreshes_the_list(self):
        window, _ = make_window(["a", "b", "c"], ["a", "b", "c"])
        window.manager.save_accounts.side_effect = OSError("disk full")
        self.assertEqual(reorder(window, 2, 0), ["c", "a", "b"])
        window._refresh_account_list.assert_called_once()


    def test_several_rows_move_together(self):
        window, _ = make_window(["a", "b", "c", "d", "e"], ["a", "b", "c", "d", "e"])
        self.assertEqual(reorder(window, [3, 1], 0), ["b", "d", "a", "c", "e"])
        window.manager.save_accounts.assert_called_once()


def mouse(kind, widget, row, dy=0, modifiers=Qt.KeyboardModifier.NoModifier):
    rect = widget.visualItemRect(widget.item(row))
    local = QPointF(rect.center().x(), rect.center().y() + dy)
    glob = QPointF(widget.viewport().mapToGlobal(local.toPoint()))
    button = Qt.MouseButton.LeftButton
    buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else button
    return QMouseEvent(kind, local, glob, button, buttons, modifiers)


class DragFilterTests(unittest.TestCase):
    def setUp(self):
        QApplication.instance() or QApplication([])
        self.widget = QListWidget()
        self.widget.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        for name in ["a", "b", "c", "d", "e"]:
            item = QListWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self.widget.addItem(item)
        self.widget.resize(200, 300)
        self.widget.show()
        self.addCleanup(self.widget.deleteLater)
        self.drag = ui._DragDropFilter(self.widget)
        self.addCleanup(self.drag.cleanup)
        self.emitted = []
        self.drag.reorder_requested.connect(lambda rows, to: self.emitted.append((rows, to)))

    def send(self, kind, row, dy=0, modifiers=Qt.KeyboardModifier.NoModifier):
        event = mouse(kind, self.widget, row, dy, modifiers)
        self.drag.eventFilter(self.widget.viewport(), event)

    def test_hold_is_short(self):
        self.assertLessEqual(ui._DragDropFilter.HOLD_MS, 250)

    def test_moving_a_selected_row_drags_the_whole_selection_without_a_hold(self):
        for row in (1, 3):
            self.widget.item(row).setSelected(True)
        self.send(QEvent.Type.MouseButtonPress, 1)
        self.send(QEvent.Type.MouseMove, 4, dy=8)
        self.assertTrue(self.drag._dragging)
        self.assertEqual(sorted(self.widget.row(i) for i in self.widget.selectedItems()), [1, 3])
        self.send(QEvent.Type.MouseButtonRelease, 4, dy=8)
        self.assertEqual(self.emitted, [([1, 3], 5)])

    def test_quick_move_on_an_unselected_row_does_not_drag(self):
        self.send(QEvent.Type.MouseButtonPress, 0)
        self.send(QEvent.Type.MouseMove, 2)
        self.assertFalse(self.drag._dragging)
        self.send(QEvent.Type.MouseButtonRelease, 2)
        self.assertEqual(self.emitted, [])

    def test_hold_on_an_unselected_row_drags_only_that_row(self):
        self.widget.item(3).setSelected(True)
        self.send(QEvent.Type.MouseButtonPress, 0)
        self.drag._on_hold_confirmed()
        self.send(QEvent.Type.MouseMove, 2, dy=8)
        self.send(QEvent.Type.MouseButtonRelease, 2, dy=8)
        self.assertEqual(self.emitted, [([0], 3)])

    def test_ctrl_click_never_starts_a_drag(self):
        self.widget.item(1).setSelected(True)
        self.send(QEvent.Type.MouseButtonPress, 1, modifiers=Qt.KeyboardModifier.ControlModifier)
        self.assertFalse(self.drag._hold_timer.isActive())

    def test_holding_still_then_releasing_is_a_click(self):
        for row in (1, 3):
            self.widget.item(row).setSelected(True)
        self.send(QEvent.Type.MouseButtonPress, 3)
        self.drag._on_hold_confirmed()
        self.send(QEvent.Type.MouseButtonRelease, 3)
        self.assertEqual(self.emitted, [])
        self.assertEqual([self.widget.row(i) for i in self.widget.selectedItems()], [3])


if __name__ == "__main__":
    unittest.main()
