import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from utils import atomic_io, data_access



def icacls(path, *arguments):
    subprocess.run(["icacls", path, *arguments], check=True, capture_output=True)


class DataAccessTests(unittest.TestCase):
    def setUp(self):
        base = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = os.path.join(base, "AccountManagerData")
        os.mkdir(self.folder)
        self.user = data_access._user_sid()
        self.file = os.path.join(self.folder, "recent_games.json")

    def write(self, path, text="[]"):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def permissions(self, path):
        return subprocess.run(["icacls", path], capture_output=True, text=True).stdout

    def test_a_private_folder_is_opened_for_the_user(self):
        self.write(self.file)
        self.assertIn(self.folder, data_access.find_locked(self.folder, self.user))
        self.assertTrue(data_access.unlock_data_dir(self.folder))
        self.assertEqual(data_access.find_locked(self.folder, self.user), [])
        later = os.path.join(self.folder, "groups.json")
        atomic_io.write_json_atomic(later, {})
        self.assertFalse(data_access._is_locked(later, self.user))
        for path in (self.folder, self.file, later):
            self.assertIn(os.environ["USERNAME"].lower(), self.permissions(path).lower())

    def test_a_normal_folder_is_left_alone(self):
        icacls(self.folder, "/inheritance:r", "/grant:r", f"*{self.user}:(OI)(CI)F")
        self.write(self.file)
        with patch.object(data_access, "_unlock") as unlock:
            self.assertTrue(data_access.unlock_data_dir(self.folder))
            self.assertTrue(data_access.unlock_data_dir(os.path.join(self.folder, "missing")))
        unlock.assert_not_called()

    def test_failing_to_unlock_never_stops_the_app(self):
        with patch.object(data_access, "find_locked", return_value=[self.file]), patch.object(data_access, "_unlock") as unlock:
            self.assertFalse(data_access.unlock_data_dir(self.folder))
            self.assertEqual(unlock.call_count, 1)
            unlock.side_effect = OSError("blocked")
            self.assertFalse(data_access.unlock_data_dir(self.folder))

    def test_saving_over_a_folder_leaves_it_alone(self):
        os.mkdir(self.file)
        with self.assertRaises(OSError):
            atomic_io.write_json_atomic(self.file, [])
        self.assertEqual(os.listdir(self.folder), ["recent_games.json"])

    def test_saving_keeps_every_locked_file(self):
        for text in ("first", "second"):
            self.write(self.file, text)
            icacls(self.file, "/deny", f"*{self.user}:(RD)")
            atomic_io.write_json_atomic(self.file, ["new"])
        with open(self.file, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), ["new"])
        for name, text in ((".locked", "first"), (".locked2", "second")):
            icacls(self.file + name, "/remove:d", f"*{self.user}")
            with open(self.file + name, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), text)


if __name__ == "__main__":
    unittest.main()
