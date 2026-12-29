import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import win32crypt

from classes.operation_result import OperationResult
from features import account_actions as actions, app_login, launch_monitor

COOKIE = "_|WARNING:-DO-NOT-SHARE-THIS.--fake|_FAKE"


def cookie_file(plain):
    blob = win32crypt.CryptProtectData(plain, None, None, None, None, 0)
    return json.dumps({"CookiesVersion": "1", "CookiesData": base64.b64encode(blob).decode()}).encode()


def logged_in(cookie=COOKIE):
    return cookie_file(f"#HttpOnly_.roblox.com\tTRUE\t/\tTRUE\t0\t.ROBLOSECURITY\t{cookie}; ".encode())


LOGGED_IN = logged_in()
SLEEP = "import time; time.sleep(30)"


class AppLoginTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": folder}))
        storage = os.path.join(folder, "Roblox", "LocalStorage")
        os.makedirs(storage)
        self.cookies = os.path.join(storage, "RobloxCookies.dat")
        self.app_storage = os.path.join(storage, "appStorage.json")
        self.write(self.cookies, b"old cookies")
        self.write(self.app_storage, b"old storage")
        self.manager = MagicMock()
        self.manager.accounts = {}
        self.games = []
        self.manager.import_cookie_account_result.return_value = OperationResult.success("added", data="user")
        self.speed = 10
        self.enterContext(patch.object(app_login, "time", SimpleNamespace(
            time=time.time,
            monotonic=lambda: time.monotonic() * self.speed,
            sleep=lambda seconds: time.sleep(seconds / self.speed),
        )))
        self.running = self.enterContext(patch.object(app_login.actions, "is_roblox_running", return_value=False))
        self.multi = self.enterContext(patch.object(app_login.actions, "is_multi_roblox_running", return_value=False))
        self.enterContext(patch.object(app_login.presence, "get_roblox_processes", side_effect=self.processes))
        self.settings = {"roblox_launcher": "froststrap", "custom_roblox_launcher_path": "custom.exe"}
        self.enterContext(patch.object(app_login.actions, "load_ui_settings", side_effect=lambda: self.settings))
        self.process = None

    def write(self, path, data):
        with open(path, "wb") as handle:
            handle.write(data)

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def processes(self, force=False):
        found = {}
        for child in [self.process, *self.games]:
            if child is not None and child.poll() is None:
                process = psutil.Process(child.pid)
                found[process.pid] = (process.create_time(), process)
        return found

    def open_game(self, *args):
        game = subprocess.Popen([sys.executable, "-c", SLEEP, *args])
        self.addCleanup(game.wait)
        self.addCleanup(game.kill)
        self.games.append(game)
        return game

    def when_ready(self, callback):
        callback()

    def assert_no_session(self):
        self.assertFalse(os.path.exists(self.cookies))
        self.assertFalse(os.path.exists(self.app_storage))

    def run_login(self, on_open=lambda: None, seconds=30, timeout=5):
        def open_app(*_args):
            self.assert_no_session()
            self.process = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"])
            self.addCleanup(self.process.wait)
            self.when_ready(on_open)
            return OperationResult.success()

        with patch.object(app_login.RobloxAPI, "_execute_launch", side_effect=open_app) as self.launch:
            return app_login.login(self.manager, timeout=timeout * self.speed)

    def assert_restored(self):
        self.assertEqual(self.read(self.cookies), b"old cookies")
        self.assertEqual(self.read(self.app_storage), b"old storage")
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.cookies))), ["RobloxCookies.dat", "appStorage.json"])
        self.assertFalse(launch_monitor.LAUNCH_LOCK.locked())

    def test_login_is_imported_and_session_restored(self):
        def log_in():
            self.write(self.cookies, LOGGED_IN)
            self.write(self.app_storage, b"new storage")

        result = self.run_login(log_in)
        self.assertTrue(result)
        self.manager.import_cookie_account_result.assert_called_once_with(COOKIE)
        self.assertIsNotNone(self.process.poll())
        self.assert_restored()

    def test_read_only_flag_is_restored(self):
        os.chmod(self.cookies, stat.S_IREAD)
        self.addCleanup(lambda: os.chmod(self.cookies, stat.S_IWRITE))
        self.assertTrue(self.run_login(lambda: self.write(self.cookies, LOGGED_IN)))
        self.assertFalse(os.access(self.cookies, os.W_OK))
        self.assert_restored()

    def test_new_files_are_removed_when_there_was_no_session(self):
        os.remove(self.cookies)
        os.remove(self.app_storage)
        self.assertTrue(self.run_login(lambda: self.write(self.cookies, LOGGED_IN)))
        self.assertEqual(os.listdir(os.path.dirname(self.cookies)), [])

    def test_the_chosen_launcher_opens_the_app(self):
        self.run_login(lambda: self.write(self.cookies, LOGGED_IN))
        self.launch.assert_called_once_with(
            "roblox-player:1+launchmode:app+robloxLocale:en_us+gameLocale:en_us", "froststrap", "custom.exe",
        )

    def test_closing_roblox_ends_the_login(self):
        result = self.run_login(seconds=0.5)
        self.assertEqual(result.code, app_login.CLOSED_CODE)
        self.manager.import_cookie_account_result.assert_not_called()
        self.assert_restored()

    def test_cookie_written_while_closing_is_still_used(self):
        real_read, closed = app_login.read_cookie, []

        def read():
            if self.process.poll() is not None:
                closed.append(True)
                self.write(self.cookies, LOGGED_IN)
            return real_read()

        with patch.object(app_login, "read_cookie", side_effect=read):
            self.assertTrue(self.run_login(seconds=0.5))
        self.assertTrue(closed)
        self.assert_restored()

    def test_a_launcher_that_never_opens_roblox_times_out(self):
        self.speed = 600
        with patch("builtins.print") as log, \
                patch.object(app_login.RobloxAPI, "_execute_launch", return_value=OperationResult.success()):
            self.assertEqual(app_login.login(self.manager).code, "APP_LOGIN_OPEN_TIMEOUT")
        self.assertEqual(sum("confirm the launch" in str(call) for call in log.call_args_list), 1)
        self.assert_restored()

    def run_launcher(self, seconds, opens_after=None):
        def launch(url, *_args):
            launcher = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})", url])
            self.addCleanup(launcher.wait)
            if opens_after is not None:
                def open_roblox():
                    self.process = subprocess.Popen([sys.executable, "-c", SLEEP])
                    self.addCleanup(self.process.wait)
                    self.when_ready(lambda: self.write(self.cookies, LOGGED_IN))
                timer = threading.Timer(opens_after, open_roblox)
                self.addCleanup(timer.join)
                timer.start()
            return OperationResult.success()

        with patch.object(app_login.RobloxAPI, "_execute_launch", side_effect=launch):
            started = time.monotonic()
            return app_login.login(self.manager, timeout=8 * self.speed), time.monotonic() - started

    def test_closing_the_launcher_ends_the_login(self):
        result, seconds = self.run_launcher(1)
        self.assertEqual(result.code, app_login.CLOSED_CODE)
        self.assertLess(seconds, 4)
        self.assert_restored()

    def test_an_open_launcher_is_waited_for(self):
        result, _ = self.run_launcher(2, opens_after=1.5)
        self.assertTrue(result)
        self.assertIsNotNone(self.process.poll())
        self.assert_restored()

    def test_slow_launchers_are_waited_for(self):
        def open_later(*_args):
            started = time.monotonic()
            visible = self.processes
            self.process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            self.addCleanup(self.process.wait)
            app_login.presence.get_roblox_processes.side_effect = (
                lambda force=False: visible() if time.monotonic() - started > 0.6 else {}
            )
            self.when_ready(lambda: self.write(self.app_storage, b"new storage"))
            return OperationResult.success()

        with patch.object(app_login.RobloxAPI, "_execute_launch", side_effect=open_later):
            result = app_login.login(self.manager, timeout=1.5 * self.speed)
        self.assertEqual(result.code, "APP_LOGIN_TIMEOUT")
        self.assertIsNotNone(self.process.poll())
        self.assert_restored()

    def test_timeout_restores(self):
        self.assertEqual(self.run_login(timeout=0.2).code, "APP_LOGIN_TIMEOUT")
        self.assert_restored()

    def test_failed_open_restores(self):
        failure = OperationResult.failure("LAUNCHER_NOT_FOUND", "missing", "missing")
        with patch.object(app_login.RobloxAPI, "_execute_launch", return_value=failure):
            self.assertIs(app_login.login(self.manager), failure)
        self.assert_restored()

    def test_failed_import_still_restores(self):
        failure = OperationResult.failure("COOKIE_INVALID", "bad", "bad")
        self.manager.import_cookie_account_result.return_value = failure
        self.assertIs(self.run_login(lambda: self.write(self.cookies, LOGGED_IN)), failure)
        self.assert_restored()

    def test_locked_file_keeps_the_session(self):
        with open(self.app_storage, "rb"):
            result = app_login.login(self.manager)
        self.assertEqual(result.code, "APP_LOGIN_BACKUP_FAILED")
        self.assert_restored()

    def test_failed_restore_keeps_the_backup_for_the_next_start(self):
        held = []

        def log_in():
            self.write(self.cookies, LOGGED_IN)
            held.append(open(self.cookies, "rb"))

        result = self.run_login(log_in)
        self.assertTrue(result)
        self.assertIn("could not be restored", result.message)
        self.assertEqual(self.read(self.app_storage), b"old storage")
        held[0].close()
        self.assertTrue(app_login.restore_leftovers())
        self.assert_restored()

    def test_leftovers_wait_until_roblox_is_closed(self):
        os.replace(self.cookies, self.cookies + ".ram-backup")
        self.write(self.cookies, b"interrupted login")
        self.running.return_value = True
        self.assertFalse(app_login.restore_leftovers())
        self.assertEqual(self.read(self.cookies), b"interrupted login")
        self.running.return_value = False
        self.assertTrue(app_login.restore_leftovers())
        self.assert_restored()

    def test_blocked_states_never_touch_the_session(self):
        game = self.open_game()
        self.assertEqual(app_login.login(self.manager).code, "APP_LOGIN_ROBLOX_OPEN")
        self.assertIsNone(game.poll())
        self.assert_restored()
        with launch_monitor.LAUNCH_LOCK:
            self.assertEqual(app_login.login(self.manager).code, "ROBLOX_LAUNCH_IN_PROGRESS")
        self.assert_restored()


class OpenGamesTests(AppLoginTests):
    def setUp(self):
        super().setUp()
        self.multi.return_value = True
        self.lookup = self.enterContext(patch.object(
            app_login.RobloxAPI, "get_user_info_from_api", side_effect=lambda cookie: self.owners[cookie],
        ))
        self.owners = {COOKIE: ("new", 1), COOKIE + "GAME": ("player", 2)}
        self.game_user = self.enterContext(patch.object(app_login.presence, "_get_user_id_from_pid", return_value="2"))
        self.state = {"mode": "default", "mutexes": [{"name": "test", "handle": None, "owned": False}]}
        self.enterContext(patch.object(actions, "_mr_handle", self.state))
        self.addCleanup(actions._release_multi_roblox_resources, self.state)
        self.assertEqual(actions._try_storage_locks(self.state), [])
        self.game = self.open_game()
        self.enterContext(patch.object(app_login, "_has_window", side_effect=lambda clients: self.window))
        self.window = True
        self.pending = []
        real_release = app_login._release_files

        def release(held):
            real_release(held)
            while self.pending:
                self.pending.pop()()

        self.enterContext(patch.object(app_login, "_release_files", side_effect=release))

    def when_ready(self, callback):
        self.pending.append(callback)

    def assert_no_session(self):
        for path in (self.cookies, self.app_storage):
            for mode in ("rb", "wb"):
                with self.assertRaises(OSError), open(path, mode):
                    pass

    def assert_restored(self):
        self.assertIsNone(self.game.poll())
        self.assertTrue(self.state["cookie_lock"] and self.state["app_storage_lock"])
        self.assertNotIn("paused", self.state)
        for path in (self.cookies, self.app_storage):
            with self.assertRaises(OSError):
                self.read(path)
        for key in ("cookie_lock", "app_storage_lock"):
            actions._unlock_storage_file(self.state.pop(key))
        super().assert_restored()
        self.assertEqual(actions._try_storage_locks(self.state), [])

    # these only make sense without Multi Roblox
    test_new_files_are_removed_when_there_was_no_session = None
    test_locked_file_keeps_the_session = None
    test_failed_restore_keeps_the_backup_for_the_next_start = None
    test_leftovers_wait_until_roblox_is_closed = None
    test_blocked_states_never_touch_the_session = None
    test_read_only_flag_is_restored = None

    def test_a_login_written_by_an_open_game_is_ignored(self):
        def game_then_user(cookie):
            if cookie != COOKIE:
                self.write(self.cookies, LOGGED_IN)
            return self.owners[cookie]

        self.lookup.side_effect = game_then_user
        self.assertTrue(self.run_login(lambda: self.write(self.cookies, logged_in(COOKIE + "GAME"))))
        self.manager.import_cookie_account_result.assert_called_once_with(COOKIE)
        self.assert_restored()

    def test_files_stay_locked_until_the_window_is_shown(self):
        self.window = False
        wrote = []
        result = self.run_login(lambda: wrote.append(self.process.poll()), seconds=0.5)
        self.assertEqual(result.code, app_login.CLOSED_CODE)
        self.assertNotEqual(wrote, [None])
        self.assertTrue(self.run_login(lambda: self.write(self.cookies, LOGGED_IN)))
        self.assert_restored()

    def test_a_login_overwritten_by_an_open_game_is_not_lost(self):
        lookups = []

        def offline_once(cookie):
            lookups.append(cookie)
            if len(lookups) == 1:
                self.write(self.cookies, logged_in(COOKIE + "GAME"))
                raise OSError("offline")
            return self.owners[cookie]

        self.lookup.side_effect = offline_once
        self.assertTrue(self.run_login(lambda: self.write(self.cookies, LOGGED_IN)))
        self.manager.import_cookie_account_result.assert_called_once_with(COOKIE)
        self.assert_restored()

    def test_an_open_account_is_never_imported(self):
        result = self.run_login(lambda: self.write(self.cookies, logged_in(COOKIE + "GAME")), seconds=1)
        self.assertEqual(result.code, app_login.CLOSED_CODE)
        self.assertEqual(self.lookup.call_count, 1)
        self.manager.import_cookie_account_result.assert_not_called()
        self.assert_restored()

    def test_saved_accounts_are_rejected_when_a_game_is_unidentified(self):
        self.game_user.return_value = None
        self.manager.accounts = {"player": {"user_id": 2}}
        self.run_login(lambda: self.write(self.cookies, logged_in(COOKIE + "GAME")), seconds=1)
        self.manager.import_cookie_account_result.assert_not_called()
        self.assertTrue(self.run_login(lambda: self.write(self.cookies, LOGGED_IN)))
        self.assert_restored()

    def test_an_owner_that_cannot_be_checked_is_never_imported(self):
        self.lookup.side_effect = OSError("offline")
        result = self.run_login(lambda: self.write(self.cookies, LOGGED_IN), timeout=0.5)
        self.assertEqual(result.code, "APP_LOGIN_TIMEOUT")
        self.manager.import_cookie_account_result.assert_not_called()
        self.assert_restored()

    def test_a_game_started_during_the_login_is_left_alone(self):
        def log_in():
            self.open_game("roblox-player:1+launchmode:play+gameinfo:ticket")
            self.write(self.cookies, LOGGED_IN)

        self.assertTrue(self.run_login(log_in))
        self.assertIsNotNone(self.process.poll())
        self.assertTrue(all(game.poll() is None for game in self.games))
        self.assert_restored()

    def test_the_handle64_monitor_cannot_relock_during_a_login(self):
        missing = []

        def log_in():
            missing.extend(actions._try_storage_locks(self.state))
            self.write(self.cookies, LOGGED_IN)

        self.assertTrue(self.run_login(log_in))
        self.assertEqual(missing, ["RobloxCookies.dat", "appStorage.json"])
        self.assert_restored()

    def test_turning_multi_roblox_off_during_a_login_leaves_nothing_locked(self):
        def log_in():
            actions._release_multi_roblox_resources(self.state)
            self.write(self.cookies, LOGGED_IN)

        self.assertTrue(self.run_login(log_in))
        self.assertIsNone(self.game.poll())
        self.assertEqual((self.read(self.cookies), self.read(self.app_storage)), (b"old cookies", b"old storage"))

    def test_a_failed_relock_is_reported(self):
        with patch.object(actions, "resume_storage_locks", return_value=False):
            result = self.run_login(seconds=0.5)
        self.assertEqual(result.code, "APP_LOGIN_CLEANUP_FAILED")
        self.assertIn("Turn it off and on", result.message)

    def test_a_launch_slot_that_is_not_ready_changes_nothing(self):
        failure = OperationResult.failure("MULTI_ROBLOX_NOT_READY", "x", "x")
        with patch.object(launch_monitor, "wait_for_launch_slot", return_value=failure):
            self.assertIs(app_login.login(self.manager), failure)
        self.assert_restored()


if __name__ == "__main__":
    unittest.main()
