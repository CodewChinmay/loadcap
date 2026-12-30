"""sysmon.sample() on a Windows whose performance counters are broken: psutil can't read the swap there."""
import psutil

from loadcap import sysmon


def test_a_sample_without_a_readable_swap(monkeypatch):
    def broken():
        raise OSError("PdhAddEnglishCounterW failed")

    monkeypatch.setattr(sysmon.system, "WINDOWS", True)
    monkeypatch.setattr(sysmon, "swap_usage_mb", broken)
    monkeypatch.setattr(psutil, "swap_memory", broken)
    got = sysmon.sample()
    assert (got["swap_total_mb"], got["swap_used_mb"]) == (0, 0)
    assert got["ram_total_gb"] > 0
