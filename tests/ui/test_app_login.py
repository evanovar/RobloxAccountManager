import unittest
from unittest.mock import MagicMock, patch

from classes.operation_result import OperationResult
from utils import ui


class AppLoginHandlerTests(unittest.TestCase):
    def test_login_starts_without_a_dialog(self):
        window = MagicMock()
        with patch.object(ui.app_login_mod, "add_account_app") as start:
            ui.AccountManagerUIQt._on_add_account_app(window)
        start.assert_called_once_with(window.manager, on_done=window._on_app_login_done)

    def test_closing_roblox_is_silent_and_other_results_are_shown(self):
        closed = OperationResult.failure(ui.app_login_mod.CLOSED_CODE, "", "")
        for result, shown in ((closed, False), (OperationResult.success("added"), True), (OperationResult.failure("X", "x", "x"), True)):
            with self.subTest(result=result):
                window = MagicMock()
                ui.AccountManagerUIQt._on_app_login_done(window, bool(result), result)
                self.assertEqual(window._on_add_done.called, shown)


if __name__ == "__main__":
    unittest.main()
