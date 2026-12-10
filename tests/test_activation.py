"""模拟进程内存验证热激活，不向真实客户端写入。"""

import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from wecom_automation._core import _UIAActivator as Activator, UIAActivationError


class RemoteMemory:
    def __init__(self, fail_write=False, fail_rollback=False, fail_flush=False):
        self.memory = {0x1000: b"\x55\x8b\xec\x83\xec"}
        self.allocated = []
        self.freed = []
        self.protections = []
        self.fail_write = fail_write
        self.fail_rollback = fail_rollback
        self.fail_flush = fail_flush

    def allocate(self, size):
        self.allocated.append(size)
        return 0xF0000000

    def free(self, address):
        self.freed.append(address)

    def protect(self, address, size, protection):
        self.protections.append((address, protection))
        return 0x20

    def flush(self, address, size):
        if self.fail_flush:
            raise UIAActivationError("flush failed")

    def read(self, address, size):
        return self.memory[address][:size]

    def write(self, address, data):
        self.memory[address] = data
        if address == 0x1000 and self.fail_write:
            self.memory[address] = data[:2]
            self.fail_write = self.fail_rollback
            raise UIAActivationError("partial write")


class ActivationTests(unittest.TestCase):
    def test_patch_once_allocates_only_outside_dry_run(self):
        pe = SimpleNamespace(FILE_HEADER=SimpleNamespace(Machine=0x14C),
                             OPTIONAL_HEADER=SimpleNamespace(SizeOfImage=0x10000),
                             sections=[SimpleNamespace(Name=b".text", VirtualAddress=0x1000, Misc_VirtualSize=0x1000)])
        for dry_run in (True, False):
            remote = RemoteMemory()
            remote.handle = 1
            remote.close = lambda: None
            with self.subTest(dry_run=dry_run), patch("wecom_automation._core.win32process.GetWindowThreadProcessId", return_value=(1, 42)), patch(
                "wecom_automation._core._RemoteProcess", return_value=remote
            ), patch.object(Activator, "_module_map", return_value={"duilib.dll": (1, "dll"), "wxwork.exe": (2, "exe")}), patch(
                "wecom_automation._core.pefile.PE", return_value=pe
            ), patch.object(Activator, "_find_flag_rvas", return_value=[]), patch.object(
                Activator, "_find_onget_rva", return_value=0x9000
            ), patch.object(Activator, "_resolve_handle_message", return_value=(0x1000, False, 5)), patch.object(
                Activator, "_find_cave_rva", return_value=None
            ), patch.object(Activator, "wake_window", return_value=True):
                self.assertEqual(Activator.patch_once(hwnd=123, dry_run=dry_run), 42)
                self.assertEqual(remote.allocated, [] if dry_run else [65])

    def test_62_byte_cave_uses_allocation(self):
        section = SimpleNamespace(Name=b".text", VirtualAddress=0x2000,
                                  get_data=lambda: b"\x90" + b"\xcc" * 62)
        self.assertIsNone(Activator._find_cave_rva(SimpleNamespace(sections=[section])))
        remote = RemoteMemory()
        Activator._install_stub(remote, 0x1000, None, 20)
        self.assertEqual(remote.allocated, [65])
        self.assertEqual(remote.freed, [])
        self.assertEqual(len(remote.memory[0xF0000000]), 65)
        self.assertEqual(remote.memory[0x1000], b"\xe9" + struct.pack("<I", (0xF0000000 - 0x1005) & 0xFFFFFFFF))
        self.assertIn((0xF0000000, 0x20), remote.protections)

    def test_existing_cave_does_not_allocate(self):
        remote = RemoteMemory()
        Activator._install_stub(remote, 0x1000, 0x2000, 20)
        self.assertEqual(remote.allocated, [])
        self.assertEqual(remote.freed, [])
        self.assertEqual(remote.protections[-1], (0x2000, 0x20))

    def test_partial_entry_write_is_rolled_back_before_free(self):
        remote = RemoteMemory(fail_write=True)
        with self.assertRaises(UIAActivationError):
            Activator._install_stub(remote, 0x1000, None, 20)
        self.assertEqual(remote.memory[0x1000], b"\x55\x8b\xec\x83\xec")
        self.assertEqual(remote.freed, [0xF0000000])

    def test_failed_rollback_keeps_jump_destination_alive(self):
        remote = RemoteMemory(fail_write=True, fail_rollback=True)
        with self.assertRaises(UIAActivationError):
            Activator._install_stub(remote, 0x1000, None, 20)
        self.assertEqual(remote.freed, [])

    def test_failure_before_entry_write_releases_allocation(self):
        remote = RemoteMemory(fail_flush=True)
        with self.assertRaises(UIAActivationError):
            Activator._install_stub(remote, 0x1000, None, 20)
        self.assertEqual(remote.memory[0x1000], b"\x55\x8b\xec\x83\xec")
        self.assertEqual(remote.freed, [0xF0000000])

    def test_existing_jump_must_match_known_patch(self):
        remote = RemoteMemory()
        Activator._install_stub(remote, 0x1000, None, 20)
        remote.memory[0x1000] += b"\x00"
        remote.memory[0x3000] = struct.pack("<20I", 0x1000, 0, 0, 0, 0, 0x9000, *([0] * 14))
        remote.read_u32 = lambda address: 0x3000
        with patch("wecom_automation._core._USER32.GetWindowLongW", return_value=0x2000), patch.object(
            Activator, "_resolves_to", side_effect=lambda remote, entry, target, base, size: entry == target
        ):
            args = (remote, 123, 0x9000, 0, 0x10000, (0x1000, 0x2000))
            self.assertEqual(Activator._resolve_handle_message(*args), (0x1000, True, 5))
            remote.memory[0xF0000000] = b"\x90" * 65
            with self.assertRaisesRegex(UIAActivationError, "未知补丁"):
                Activator._resolve_handle_message(*args)

    def test_x64_client_rejected_before_writes(self):
        remote = RemoteMemory()
        remote.handle = 1
        remote.close = lambda: None
        with patch("wecom_automation._core.win32process.GetWindowThreadProcessId", return_value=(1, 42)), patch(
            "wecom_automation._core._RemoteProcess", return_value=remote
        ), patch.object(Activator, "_module_map", return_value={"duilib.dll": (1, "dll"), "wxwork.exe": (2, "exe")}), patch(
            "wecom_automation._core.pefile.PE", return_value=SimpleNamespace(FILE_HEADER=SimpleNamespace(Machine=0x8664))
        ):
            with self.assertRaisesRegex(UIAActivationError, "x86"):
                Activator.patch_once(hwnd=123)
        self.assertEqual(remote.allocated, [])
        self.assertEqual(remote.protections, [])


if __name__ == "__main__":
    unittest.main()
