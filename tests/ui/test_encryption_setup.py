"""First-run password setup saves only the KDF salt and encryption settings."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow, QPushButton

from classes.account_manager import RobloxAccountManager
from features import diagnostics
from utils import ui


class EncryptionSetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_setup_window(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(ui, "get_data_dir", return_value=directory))
        self.enterContext(patch("classes.account_manager.get_data_dir", return_value=directory))
        self.enterContext(patch.object(ui, "_show_info"))
        window = QMainWindow()
        self.addCleanup(self.close_window, window)
        window.manager = RobloxAccountManager()
        window._on_choose_data_folder = Mock()
        window._enc_label = QLabel(window)
        window._setup_nav_btn = Mock()
        window._normal_nav_btns = [Mock()]
        window._page_stack = Mock()
        window._update_encryption_badge = lambda: ui.AccountManagerUIQt._update_encryption_badge(window)
        window._on_setup_complete = lambda: ui.AccountManagerUIQt._on_setup_complete(window)
        window.setCentralWidget(ui.AccountManagerUIQt._build_setup_panel(window))
        return window, Path(directory)

    def test_password_confirmation_creates_a_config_without_a_fast_verifier(self):
        window, directory = self.make_setup_window()
        window._setup_continue_btn.click()
        self.assertEqual(window._setup_stack.currentIndex(), 1)
        password = "test-password-中文"
        window._setup_pw_entry1.setText(password)
        window._setup_pw_entry2.setText(password)
        window._setup_pw_confirm_btn.click()
        self.assertEqual(window._enc_label.text(), "[PASSWORD ENCRYPTED]")
        config_path = directory / "encryption_config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertNotIn("password_hash", config)
        self.assertTrue(config["salt"])
        self.assertEqual(config["encryption_method"], "password")
        manager = window.manager
        manager.accounts = {"demo": {"cookie": "synthetic-cookie"}}
        manager.save_accounts()
        payload = json.loads((directory / "saved_accounts.json").read_text(encoding="utf-8"))
        self.assertTrue(payload["encrypted"])
        self.assertNotIn("accounts", payload)
        self.assertEqual(RobloxAccountManager(password).accounts["demo"]["cookie"], "synthetic-cookie")

    def test_hardware_setup_updates_badge_and_offers_data_folder(self):
        window, _ = self.make_setup_window()
        choose = next(
            button for button in window.findChildren(QPushButton) if button.text() == "Choose Data Folder"
        )
        choose.click()
        window._on_choose_data_folder.assert_called_once()
        window._setup_hw_btn.click()
        with patch("classes.account_manager.HardwareEncryption._get_machine_id", return_value="synthetic-machine"):
            window._setup_continue_btn.click()
        self.assertEqual(window._enc_label.text(), "[HARDWARE ENCRYPTED]")
        self.assertIsNotNone(window.manager.encryptor)

    def test_password_wipe_closes_the_live_session_log(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log_dir = folder / "logs"
        log_dir.mkdir()
        log_path = log_dir / "session-test.log"
        config = folder / "encryption_config.json"
        config.write_text("{}", encoding="utf-8")
        with (
            log_path.open("w", encoding="utf-8") as handle,
            patch.object(diagnostics, "_SESSION_LOG_PATH", str(log_path)),
            patch.object(diagnostics, "_SESSION_LOG_HANDLE", handle),
        ):
            ui._wipe_password_profile(folder)
            self.assertTrue(handle.closed)
            self.assertFalse(log_dir.exists())
            self.assertFalse(config.exists())

    def close_window(self, window):
        window.close()
        window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
