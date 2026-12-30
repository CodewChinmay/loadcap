"""Cheap system sampling.

macOS: swap and memory pressure via sysctlbyname (no fork), Apple GPU utilisation via ioreg (sampled less
often). Linux: swap via psutil, memory pressure from PSI (/proc/pressure/memory) when the kernel has it,
AMD GPU utilisation from sysfs, NVIDIA from nvidia-smi.
Windows: its low-memory notification.
RAM and CPU via psutil everywhere.
"""
import ctypes
import ctypes.util
import os
import platform
import re
import subprocess
import time
from pathlib import Path

import psutil

from . import system

MAC = platform.system() == "Darwin"
LINUX = platform.system() == "Linux"

try:
    _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
except (OSError, TypeError):            # (TypeError: Windows has no "c")
    _libc = None


class _XswUsage(ctypes.Structure):
    _fields_ = [
        ("xsu_total", ctypes.c_uint64),
        ("xsu_avail", ctypes.c_uint64),
        ("xsu_used", ctypes.c_uint64),
        ("xsu_pagesize", ctypes.c_uint32),
        ("xsu_encrypted", ctypes.c_bool),
    ]


def _sysctl_struct(name, struct):
    if not MAC or _libc is None:
        raise OSError("sysctlbyname is macOS only")
    size = ctypes.c_size_t(ctypes.sizeof(struct))
    rc = _libc.sysctlbyname(name.encode(), ctypes.byref(struct), ctypes.byref(size), None, 0)
    if rc != 0:
        raise OSError(ctypes.get_errno(), "sysctlbyname %s failed" % name)
    return struct


def swap_usage_mb():
    """(total, used) in MB: the numbers of `sysctl vm.swapusage` on macOS, psutil elsewhere."""
    if MAC:
        s = _sysctl_struct("vm.swapusage", _XswUsage())
        return s.xsu_total / 1048576.0, s.xsu_used / 1048576.0
    sw = psutil.swap_memory()
    return sw.total / 1048576.0, sw.used / 1048576.0


# Linux PSI: share of the last 10 s in which some (or all) tasks were stalled on memory. These thresholds
# are deliberately high: "warn" means the system is reclaiming hard, "critical" that work is stalling.
PSI_WARN_SOME = 10.0
PSI_CRITICAL_FULL = 10.0


def _psi_memory(path="/proc/pressure/memory"):
    out = {}
    with open(path) as f:
        for line in f:
            kind, _, rest = line.partition(" ")
            m = re.search(r"avg10=([\d.]+)", rest)
            if m:
                out[kind] = float(m.group(1))
    return out


def pressure_level():
    """normal | warn | critical. macOS: kern.memorystatus_vm_pressure_level (1, 2, 4). Linux: PSI."""
    if MAC:
        v = _sysctl_struct("kern.memorystatus_vm_pressure_level", ctypes.c_int())
        return {1: "normal", 2: "warn", 4: "critical"}.get(v.value, "normal")
    if LINUX:
        psi = _psi_memory()
        if psi.get("full", 0.0) >= PSI_CRITICAL_FULL:
            return "critical"
        if psi.get("some", 0.0) >= PSI_WARN_SOME:
            return "warn"
        return "normal"
    if system.pressure is not None:
        return system.pressure()
    raise OSError("no memory pressure source on this platform")


_GPU_RE = re.compile(rb'"Device Utilization %"=(\d+)')
_gpu_cache = {"t": 0.0, "v": None}
_DRM_ROOT = Path("/sys/class/drm")


def _linux_amd_gpu_pct():
    """Highest AMD GPU busy percentage; None when no card can be read. A sleeping card is left out: a read can wake it."""
    values = []
    for path in _DRM_ROOT.glob("card*/device/gpu_busy_percent"):
        try:
            if (path.parent / "power" / "runtime_status").read_text(encoding="ascii").strip() == "suspended":
                continue
        except (OSError, ValueError):
            pass
        try:
            raw = path.read_text(encoding="ascii").strip()
            if raw.isdecimal():
                value = int(raw)
                if value <= 100:
                    values.append(value)
        except (OSError, ValueError):
            continue
    return max(values, default=None)


def _nvidia_asleep():
    """True when every NVIDIA card in sysfs sleeps. nvidia-smi would wake them."""
    states = []
    for device in _DRM_ROOT.glob("card*/device"):
        try:
            if (device / "vendor").read_text(encoding="ascii").strip() == "0x10de":
                states.append((device / "power" / "runtime_status").read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            continue
    return bool(states) and all(state == "suspended" for state in states)


def _linux_nvidia_gpu_pct():
    """Highest NVIDIA GPU utilisation; None when nvidia-smi is missing, too slow or gives no number."""
    if _nvidia_asleep():
        return None
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    values = [int(line) for line in out.splitlines() if line.strip().isdigit()]
    return max((v for v in values if v <= 100), default=None)


def gpu_pct(max_age=6.0):
    """Apple GPU utilisation (macOS) or the busiest AMD or NVIDIA GPU (Linux); None if unavailable."""
    if not (MAC or LINUX):
        return None
    now = time.time()
    if now - _gpu_cache["t"] < max_age:
        return _gpu_cache["v"]
    _gpu_cache["t"] = now
    try:
        if MAC:
            out = subprocess.run(["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"],
                                 capture_output=True, timeout=3).stdout
            m = _GPU_RE.search(out)
            _gpu_cache["v"] = int(m.group(1)) if m else None
        else:
            readings = (_linux_amd_gpu_pct(), _linux_nvidia_gpu_pct())
            _gpu_cache["v"] = max((v for v in readings if v is not None), default=None)
    except Exception:
        _gpu_cache["v"] = None
    return _gpu_cache["v"]


_cpu = {"times": psutil.cpu_times(), "pct": 0.0}


def cpu_pct():
    """CPU used since the last call, in percent of the machine. (psutil.cpu_percent remembers its last reading for each thread:
    the fast loop reads in a pool of them, and got 0 from a new one, and an average over minutes from one long idle.)"""
    old, new = _cpu["times"], psutil.cpu_times()
    d = {k: max(0.0, getattr(new, k) - getattr(old, k)) for k in new._fields}
    # (Linux: time for guests is in user and nice already, and waiting for a disk is no use of the CPU)
    whole = sum(d.values()) - d.get("guest", 0) - d.get("guest_nice", 0)
    if whole > 0:
        _cpu.update(times=new, pct=round(100.0 * (whole - d["idle"] - d.get("iowait", 0)) / whole, 1))
    return _cpu["pct"]


class _VMStatistics64(ctypes.Structure):         # <mach/vm_statistics.h>
    _fields_ = ([(n, ctypes.c_uint32) for n in ("free", "active", "inactive", "wired")] +
                [(n, ctypes.c_uint64) for n in ("zero_fill", "reactivations", "pageins", "pageouts", "faults", "cow_faults",
                                                "lookups", "hits", "purges")] +
                [(n, ctypes.c_uint32) for n in ("purgeable", "speculative")] +
                [(n, ctypes.c_uint64) for n in ("decompressions", "compressions", "swapins", "swapouts")] +
                [(n, ctypes.c_uint32) for n in ("compressor", "throttled", "external", "internal")] +
                [("in_compressor", ctypes.c_uint64)])


_host = None


def _ram_kinds():
    """macOS: {ram_free_gb: nobody uses it, ram_file_gb: file cache, ram_app_gb: memory of programs, without what is
    compressed or wired}, for admission (Core._ram_free). {} elsewhere, and when it cannot be read."""
    global _host
    if not MAC or _libc is None:
        return {}
    try:
        if _host is None:
            _libc.mach_host_self.restype = ctypes.c_uint32
            _host = ctypes.c_uint32(_libc.mach_host_self())     # (once: every call would add a reference to the port)
        s = _VMStatistics64()
        n = ctypes.c_uint32(ctypes.sizeof(s) // 4)
        if _libc.host_statistics64(_host, 4, ctypes.byref(s), ctypes.byref(n)):         # 4: HOST_VM_INFO64
            return {}
        gb = os.sysconf("SC_PAGE_SIZE") / 1073741824.0
        # (speculative pages, read ahead from files, are counted as free and as file cache)
        return {"ram_free_gb": round(max(0, s.free - s.speculative) * gb, 2), "ram_file_gb": round(s.external * gb, 2),
                "ram_app_gb": round(s.internal * gb, 2)}
    except (OSError, AttributeError, ValueError):
        return {}


def ram():
    """The free memory in sample(), as it is now."""
    return dict(_ram_kinds(), ram_available_gb=round(psutil.virtual_memory().available / 1073741824.0, 2))


def sample():
    vm = psutil.virtual_memory()
    try:
        swap_total, swap_used = swap_usage_mb()
    except Exception:
        if system.WINDOWS:      # its performance counters are broken: no reason not to start, the guard doesn't use swap there
            swap_total = swap_used = 0.0
        else:
            sw = psutil.swap_memory()
            swap_total, swap_used = sw.total / 1048576.0, sw.used / 1048576.0
    try:
        pressure = pressure_level()
    except Exception:
        pressure = "normal"
    return {
        "cpu_pct": cpu_pct(),
        "cores": psutil.cpu_count(logical=True),
        **_ram_kinds(),
        "ram_total_gb": round(vm.total / 1073741824.0, 2),
        # psutil 'available': macOS free + inactive, which includes memory of running jobs; Linux MemAvailable
        "ram_available_gb": round(vm.available / 1073741824.0, 2),
        "ram_used_pct": round(vm.percent, 1),
        "pressure": pressure,
        "swap_used_mb": round(swap_used, 1),
        "swap_total_mb": round(swap_total, 1),
        "gpu_pct": gpu_pct(),
        "ts": time.time(),
    }
