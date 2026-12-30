import mmap
import struct
import unittest
import uuid
from unittest.mock import MagicMock, patch

from classes.roblox_api import RobloxAPI
from features import window_link

LIVE = (0x1234, 4000)
CLOSED = (0x5678, 4004)
REST = struct.pack("<IQQ", 0x2010, 0, 0xFFFFFFFFFFFFFFFF)


class WindowLinkTests(unittest.TestCase):
    def setUp(self):
        self.exe = f"C:\\Test\\{uuid.uuid4()}\\RobloxPlayerBeta.exe"
        self.memory = mmap.mmap(-1, 4096, tagname=self.exe.replace("\\", "_") + ".shm")
        self.addCleanup(self.memory.close)
        self.clients = {LIVE[1]: self.client(1.0)}
        self.windows = {LIVE[1]: [LIVE[0]]}
        self.enterContext(patch.object(
            window_link.presence, "get_roblox_processes", side_effect=lambda force=False: dict(self.clients),
        ))
        self.enterContext(patch.object(window_link.presence, "get_windows_by_pid", side_effect=lambda pids: self.windows))
        self.enterContext(patch.object(window_link.win32gui, "GetClassName", return_value="WINDOWSCLIENT"))
        self.enterContext(patch.object(
            window_link.win32gui, "IsWindow", side_effect=lambda hwnd: any(hwnd in w for w in self.windows.values()),
        ))
        self.enterContext(patch.object(
            window_link.win32process, "GetWindowThreadProcessId",
            side_effect=lambda hwnd: (1, next(pid for pid, w in self.windows.items() if hwnd in w)),
        ))
        self.sleep = self.enterContext(patch.object(window_link.time, "sleep"))

    def client(self, created):
        return created, MagicMock(exe=MagicMock(return_value=self.exe))

    def write(self, link):
        self.memory[:32] = struct.pack("<QI", *link) + REST

    def read(self):
        self.assertEqual(self.memory[12:32], REST)
        return struct.unpack("<QI", self.memory[:12])

    def test_a_closed_window_is_replaced_by_the_newest_open_one(self):
        self.clients[4008] = self.client(2.0)
        self.windows[4008] = [0x9999]
        self.write(CLOSED)
        window_link.repair_window_link()
        self.assertEqual(self.read(), (0x9999, 4008))

    def test_a_reused_handle_is_replaced(self):
        self.write((LIVE[0], CLOSED[1]))
        window_link.repair_window_link()
        self.assertEqual(self.read(), LIVE)

    def test_working_starting_and_unknown_links_are_left_alone(self):
        for link in (LIVE, (0, 0), (CLOSED[0], 0), (1 << 40, CLOSED[1]), (CLOSED[0], 4003)):
            with self.subTest(link=link):
                self.write(link)
                window_link.repair_window_link()
                self.assertEqual(self.read(), link)
        self.sleep.assert_not_called()

    def test_a_window_that_is_still_closing_is_waited_for(self):
        self.windows = {}
        self.write(CLOSED)
        self.sleep.side_effect = lambda _: self.clients.clear()
        window_link.repair_window_link()
        self.sleep.assert_called_once()
        self.assertEqual(self.read(), CLOSED)

    def test_a_stuck_window_does_not_block_the_launch(self):
        self.windows = {}
        self.write(CLOSED)
        window_link.repair_window_link()
        self.assertEqual(self.sleep.call_count, 10)

    def test_missing_shared_memory_and_errors_are_ignored(self):
        self.memory.close()
        window_link.repair_window_link()
        with patch.object(window_link.presence, "get_roblox_processes", side_effect=OSError("denied")):
            window_link.repair_window_link()

    def test_every_launch_repairs_the_link_first(self):
        order = []
        with patch.object(window_link, "repair_window_link", side_effect=lambda: order.append("repair")), \
                patch("classes.roblox_api.os.startfile", side_effect=lambda url: order.append("launch")):
            self.assertTrue(RobloxAPI._execute_launch("roblox-player:1", "default"))
        self.assertEqual(order, ["repair", "launch"])


if __name__ == "__main__":
    unittest.main()