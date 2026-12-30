"""GPU sampling tests with fake sysfs files and no hardware requirements."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from loadcap import sysmon


class TestAmdGpu(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.drm = Path(temp.name)
        self.enter(patch.object(sysmon, "MAC", False))
        self.enter(patch.object(sysmon, "LINUX", True))
        self.enter(patch.object(sysmon, "_DRM_ROOT", self.drm, create=True))
        self.enter(patch.dict(sysmon._gpu_cache, {"t": 0, "v": None}))
        self.clock = self.enter(patch.object(sysmon.time, "time", return_value=100))
        self.smi = self.enter(patch.object(sysmon.subprocess, "run", side_effect=FileNotFoundError))

    def enter(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def card(self, index, value=None):
        path = self.drm / f"card{index}" / "device" / "gpu_busy_percent"
        path.parent.mkdir(parents=True, exist_ok=True)
        if value is not None:
            path.write_bytes(value)
        return path

    def test_one_card(self):
        self.card(0, b"37\n")
        self.assertEqual(sysmon.gpu_pct(), 37)

    def test_highest_card(self):
        self.card(0, b"12\n")
        self.card(1, b"78\n")
        self.assertEqual(sysmon.gpu_pct(), 78)

    @unittest.skipIf(os.name == "nt", "sysfs symlinks are a Linux feature")
    def test_sysfs_symlink_layout(self):
        pci_device = self.drm / "pci-device"
        pci_device.mkdir()
        (pci_device / "gpu_busy_percent").write_bytes(b"58\n")
        card = self.drm / "drm-card"
        card.mkdir()
        (card / "device").symlink_to(pci_device, target_is_directory=True)
        (self.drm / "card0").symlink_to(card, target_is_directory=True)
        self.assertEqual(sysmon.gpu_pct(), 58)

    def test_zero_is_not_missing(self):
        self.card(0, b"0\n")
        self.assertEqual(sysmon.gpu_pct(), 0)

    def test_broken_files_do_not_hide_valid_card(self):
        self.card(0, b"unknown\n")
        self.card(1).mkdir()  # Can't be read as a file, even if tests run as root.
        self.card(2, b"\xff\n")
        self.card(3, b"100\n")
        self.assertEqual(sysmon.gpu_pct(), 100)

    def test_out_of_range_values_are_skipped(self):
        self.card(0, b"-1\n")
        self.card(1, b"101\n")
        self.assertIsNone(sysmon.gpu_pct())

    def power(self, index, status):
        path = self.drm / f"card{index}" / "device" / "power" / "runtime_status"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(status)

    def test_sleeping_card_is_skipped(self):
        self.card(0, b"90\n")
        self.power(0, b"suspended\n")
        self.card(1, b"25\n")
        self.power(1, b"active\n")
        self.assertEqual(sysmon.gpu_pct(), 25)

    def test_only_sleeping_cards(self):
        self.card(0, b"90\n")
        self.power(0, b"suspended\n")
        self.assertIsNone(sysmon.gpu_pct())

    def test_sleeping_card_is_not_read(self):
        self.card(0, b"90\n")
        self.power(0, b"suspended\n")
        read, real = [], Path.read_text
        self.enter(patch.object(Path, "read_text", lambda path, *a, **k: read.append(path.name) or real(path, *a, **k)))
        self.assertIsNone(sysmon.gpu_pct())
        self.assertIn("runtime_status", read)
        self.assertNotIn("gpu_busy_percent", read)

    def test_unreadable_power_state_reads_the_card(self):
        self.card(0, b"40\n")
        self.power(0, b"\xff\n")
        self.assertEqual(sysmon.gpu_pct(), 40)

    def test_no_card(self):
        self.assertIsNone(sysmon.gpu_pct())

    def test_no_busy_percent_file(self):
        self.card(0)
        self.assertIsNone(sysmon.gpu_pct())

    def test_value_is_cached(self):
        path = self.card(0, b"45\n")
        self.assertEqual(sysmon.gpu_pct(), 45)
        path.write_bytes(b"72\n")
        self.clock.return_value = 105
        self.assertEqual(sysmon.gpu_pct(), 45)
        self.clock.return_value = 106
        self.assertEqual(sysmon.gpu_pct(), 72)

    def test_none_is_cached(self):
        self.assertIsNone(sysmon.gpu_pct())
        self.card(0, b"42\n")
        self.clock.return_value = 105
        self.assertIsNone(sysmon.gpu_pct())
        self.clock.return_value = 106
        self.assertEqual(sysmon.gpu_pct(), 42)

    def nvidia(self, stdout):
        self.smi.side_effect = None
        self.smi.return_value = subprocess.CompletedProcess([], 0, stdout=stdout)

    def test_one_nvidia_card(self):
        self.nvidia(b"37\n")
        self.assertEqual(sysmon.gpu_pct(), 37)
        self.smi.assert_called_once_with(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"], capture_output=True, timeout=3)

    def test_highest_nvidia_card(self):
        self.nvidia(b"12\n78\n")
        self.assertEqual(sysmon.gpu_pct(), 78)

    def test_nvidia_zero_is_not_missing(self):
        self.nvidia(b"0\n")
        self.assertEqual(sysmon.gpu_pct(), 0)

    def test_unreadable_nvidia_lines_are_ignored(self):
        self.nvidia(b"[N/A]\n\xff\n101\n41\n")
        self.assertEqual(sysmon.gpu_pct(), 41)

    def test_nvidia_smi_that_can_not_reach_the_driver(self):
        self.nvidia(b"NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.\n")
        self.assertIsNone(sysmon.gpu_pct())
        sysmon._gpu_cache["t"] = 0
        self.nvidia(b"GPU 0 has fallen off the bus\n")      # (a number in a sentence is no reading)
        self.assertIsNone(sysmon.gpu_pct())

    def test_nvidia_smi_failure_is_cached(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 3)):
            with self.subTest(error=error):
                sysmon._gpu_cache["t"] = 0
                self.smi.reset_mock()
                self.smi.side_effect = error
                self.assertIsNone(sysmon.gpu_pct())
                self.assertIsNone(sysmon.gpu_pct())
                self.smi.assert_called_once()

    def test_busiest_of_amd_and_nvidia(self):
        self.card(0, b"20\n")
        self.nvidia(b"65\n")
        self.assertEqual(sysmon.gpu_pct(), 65)

    def test_nvidia_failure_keeps_the_amd_value(self):
        self.card(0, b"20\n")
        self.assertEqual(sysmon.gpu_pct(), 20)

    def test_sleeping_nvidia_card_is_not_woken(self):
        self.nvidia(b"50\n")
        self.power(0, b"suspended\n")
        (self.drm / "card0" / "device" / "vendor").write_bytes(b"0x10de\n")
        self.assertIsNone(sysmon.gpu_pct())
        self.smi.assert_not_called()

    def test_awake_nvidia_card_is_read(self):
        self.nvidia(b"50\n")
        self.power(0, b"active\n")
        (self.drm / "card0" / "device" / "vendor").write_bytes(b"0x10de\n")
        self.assertEqual(sysmon.gpu_pct(), 50)

    def test_macos_ioreg_path_is_unchanged(self):
        self.card(0, b"100\n")
        self.enter(patch.object(sysmon, "MAC", True))
        self.enter(patch.object(sysmon, "LINUX", False))
        run = self.enter(patch.object(sysmon.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, stdout=b'"Device Utilization %"=31'
        )))
        self.assertEqual(sysmon.gpu_pct(), 31)
        self.assertEqual(sysmon.gpu_pct(), 31)
        run.assert_called_once_with(
            ["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"],
            capture_output=True, timeout=3,
        )

    def test_unsupported_platform_returns_none(self):
        self.card(0, b"99\n")
        self.enter(patch.object(sysmon, "LINUX", False))
        self.assertIsNone(sysmon.gpu_pct())
