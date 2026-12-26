"""Data.O.G 零第三方依赖跨平台系统资源与子进程采样器 (core/platform/resource_sampler.py).

设计原则：
1. 纯 Python 标准库 + 原生 OS 内核 API (`ctypes`)，零 `psutil`、零轮询子进程拉起，
   避免 Windows 下周期性 `tasklist`/`wmic`/`powershell` 触发 EDR 卡顿与控制台闪烁；
2. 覆盖三平台：
   - macOS (`darwin`): `/usr/lib/libSystem.B.dylib` (`proc_pidinfo(PROC_PIDTASKINFO)` +
     `mach_timebase_info` Apple Silicon 精确换算 + `proc_pid_rusage(RUSAGE_INFO_V2)` +
     `proc_listpids(PROC_PPID_ONLY)` + `proc_name`/`proc_pidpath` + `host_statistics`/`host_statistics64`)；
   - Windows (`nt`): `ctypes.WinDLL("kernel32", use_last_error=True)` (`CreateToolhelp32Snapshot` + `Process32FirstW/NextW` +
     `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetProcessTimes` + `K32GetProcessMemoryInfo` +
     `GetProcessIoCounters` + `GetSystemTimes` + `GlobalMemoryStatusEx`)；
   - Linux: `/proc` 纯文件读取 + 通用标准库兜底 (`time.process_time` / `resource.getrusage`)；
3. 递归发现当前进程子孙进程并智能分级 (`worker` 保护同步 / `vcs` 版本同步 / `browser` / `system`)，
   内置 1.5s 采样缓存与 60 点内存环形历史，零 SQLite 写入。
"""

from __future__ import annotations

import collections
import ctypes
import datetime
import os
import sys
import threading
import time
from typing import Any, Deque, Dict, Iterable, List, Optional, Set, Tuple

from core.platform.storage_paths import redact_private_storage_paths

try:
    import resource as _posix_resource
except ImportError:  # pragma: no cover - Windows
    _posix_resource = None  # type: ignore[assignment]


# =========================================================================
# 进程级良性子进程 PID 共享注册表（供 desktop_runtime 浏览器拉起等模块无上下文注册）
# =========================================================================

_GLOBAL_BENIGN_LOCK = threading.Lock()
_GLOBAL_BENIGN_PIDS: Set[int] = set()


def register_global_benign_pid(pid: Optional[int]) -> None:
    """登记无需阻断自动同步的良性子进程 PID（如桌面浏览器窗口）."""
    if pid is None:
        return
    try:
        ival = int(pid)
    except (TypeError, ValueError):
        return
    if ival <= 0:
        return
    with _GLOBAL_BENIGN_LOCK:
        _GLOBAL_BENIGN_PIDS.add(ival)


def unregister_global_benign_pid(pid: Optional[int]) -> None:
    """注销已退出的良性子进程 PID."""
    if pid is None:
        return
    try:
        ival = int(pid)
    except (TypeError, ValueError):
        return
    with _GLOBAL_BENIGN_LOCK:
        _GLOBAL_BENIGN_PIDS.discard(ival)


def get_global_benign_pids() -> Set[int]:
    """返回当前登记的良性子进程 PID 快照."""
    with _GLOBAL_BENIGN_LOCK:
        return set(_GLOBAL_BENIGN_PIDS)


# =========================================================================
# 子进程角色分类规则
# =========================================================================

_BROWSER_EXACT_NAMES = frozenset(
    {
        "chrome",
        "google chrome",
        "msedge",
        "microsoft edge",
        "firefox",
        "safari",
        "brave",
        "brave browser",
        "arc",
        "chromium",
    }
)
_BROWSER_PREFIXES = (
    "google chrome",
    "microsoft edge",
    "brave browser",
    "firefox",
    "safari",
    "chromium",
    "msedge",
    "chrome",
    "arc",
)
_SYSTEM_EXACT_NAMES = frozenset(
    {
        "explorer",
        "finder",
        "open",
        "xdg-open",
        "conhost",
        "crashpad_handler",
        "osascript",
        "windowserver",
    }
)
_VCS_EXACT_NAMES = frozenset(
    {
        "git",
        "svn",
        "ssh",
        "ssh-agent",
        "git-remote-http",
        "git-remote-https",
        "git-credential-manager",
        "git-credential-osxkeychain",
        "git-lfs",
    }
)


def _normalize_exe_name(name: str, exe_path: str = "") -> str:
    raw = str(name or "").strip()
    if not raw and exe_path:
        raw = os.path.basename(str(exe_path).strip())
    low = os.path.basename(raw).lower()
    if low.endswith(".exe"):
        low = low[:-4]
    elif low.endswith(".app"):
        low = low[:-4]
    return low.strip()


def classify_child_process(
    pid: int,
    name: str,
    exe_path: str = "",
    *,
    benign_pids: Optional[Set[int]] = None,
    vcs_pids: Optional[Set[int]] = None,
    vcs_active: bool = False,
    inherited_role: Optional[str] = None,
) -> Tuple[str, bool]:
    """判定子进程角色与是否属于阻断版本自动同步的工作子进程，返回 `(role, blocking)`."""
    if vcs_pids and pid in vcs_pids:
        return "vcs", False
    if inherited_role == "vcs":
        return "vcs", False

    norm = _normalize_exe_name(name, exe_path)

    if benign_pids and pid in benign_pids:
        if norm in _SYSTEM_EXACT_NAMES:
            return "system", False
        return "browser", False
    if inherited_role in ("browser", "system"):
        return inherited_role, False

    if norm in _BROWSER_EXACT_NAMES or any(
        norm.startswith(p + " ") or norm.startswith(p + "_") or norm.startswith(p + "-")
        for p in _BROWSER_PREFIXES
    ):
        return "browser", False

    if norm in _SYSTEM_EXACT_NAMES:
        return "system", False

    if vcs_active and (norm in _VCS_EXACT_NAMES or norm.startswith("git-") or norm.startswith("svn")):
        return "vcs", False

    return "worker", True


# =========================================================================
# macOS (Darwin) 原生 ctypes 内核探针
# =========================================================================

class _DarwinBackend:
    """macOS 零依赖 libSystem.B.dylib 采样后端（支持 Apple Silicon mach_timebase_info 换算）."""

    PROC_PIDTASKINFO = 4
    PROC_PPID_ONLY = 6
    RUSAGE_INFO_V2 = 2
    HOST_CPU_LOAD_INFO = 3
    HOST_VM_INFO64 = 4

    class _MachTimebaseInfo(ctypes.Structure):
        _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]

    class _ProcTaskInfo(ctypes.Structure):
        _fields_ = [
            ("pti_virtual_size", ctypes.c_uint64),
            ("pti_resident_size", ctypes.c_uint64),
            ("pti_total_user", ctypes.c_uint64),
            ("pti_total_system", ctypes.c_uint64),
            ("pti_threads_user", ctypes.c_uint64),
            ("pti_threads_system", ctypes.c_uint64),
            ("pti_policy", ctypes.c_int32),
            ("pti_faults", ctypes.c_int32),
            ("pti_pageins", ctypes.c_int32),
            ("pti_cow_faults", ctypes.c_int32),
            ("pti_messages_sent", ctypes.c_int32),
            ("pti_messages_received", ctypes.c_int32),
            ("pti_syscalls_mach", ctypes.c_int32),
            ("pti_syscalls_unix", ctypes.c_int32),
            ("pti_csw", ctypes.c_int32),
            ("pti_threadnum", ctypes.c_int32),
            ("pti_numrunning", ctypes.c_int32),
            ("pti_priority", ctypes.c_int32),
        ]

    class _RusageInfoV2(ctypes.Structure):
        _fields_ = [
            ("ri_uuid", ctypes.c_uint8 * 16),
            ("ri_user_time", ctypes.c_uint64),
            ("ri_system_time", ctypes.c_uint64),
            ("ri_pkg_idle_wkups", ctypes.c_uint64),
            ("ri_interrupt_wkups", ctypes.c_uint64),
            ("ri_pageins", ctypes.c_uint64),
            ("ri_wired_size", ctypes.c_uint64),
            ("ri_resident_size", ctypes.c_uint64),
            ("ri_phys_footprint", ctypes.c_uint64),
            ("ri_proc_start_abstime", ctypes.c_uint64),
            ("ri_proc_exit_abstime", ctypes.c_uint64),
            ("ri_child_user_time", ctypes.c_uint64),
            ("ri_child_system_time", ctypes.c_uint64),
            ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
            ("ri_child_interrupt_wkups", ctypes.c_uint64),
            ("ri_child_pageins", ctypes.c_uint64),
            ("ri_child_elapsed_abstime", ctypes.c_uint64),
            ("ri_diskio_bytesread", ctypes.c_uint64),
            ("ri_diskio_byteswritten", ctypes.c_uint64),
        ]

    class _VmStatistics64(ctypes.Structure):
        _fields_ = [
            ("free_count", ctypes.c_uint32),
            ("active_count", ctypes.c_uint32),
            ("inactive_count", ctypes.c_uint32),
            ("wire_count", ctypes.c_uint32),
            ("zero_fill_count", ctypes.c_uint64),
            ("reactivations", ctypes.c_uint64),
            ("pageins", ctypes.c_uint64),
            ("pageouts", ctypes.c_uint64),
            ("faults", ctypes.c_uint64),
            ("cow_faults", ctypes.c_uint64),
            ("lookups", ctypes.c_uint64),
            ("hits", ctypes.c_uint64),
            ("purges", ctypes.c_uint64),
            ("purgeable_count", ctypes.c_uint32),
            ("speculative_count", ctypes.c_uint32),
            ("decompressions", ctypes.c_uint64),
            ("compressions", ctypes.c_uint64),
            ("swapins", ctypes.c_uint64),
            ("swapouts", ctypes.c_uint64),
            ("compressor_page_count", ctypes.c_uint32),
            ("throttled_count", ctypes.c_uint32),
            ("external_page_count", ctypes.c_uint32),
            ("internal_page_count", ctypes.c_uint32),
            ("total_uncompressed_pages_in_compressor", ctypes.c_uint64),
        ]

    def __init__(self) -> None:
        self._lib: Any = None
        self._tick_to_sec: float = 1e-9
        self._total_ram_bytes: int = 0
        self._page_size: int = 4096
        try:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            lib.mach_timebase_info.argtypes = [ctypes.c_void_p]
            lib.mach_timebase_info.restype = ctypes.c_int
            lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
            lib.proc_pidinfo.restype = ctypes.c_int
            lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            lib.proc_pid_rusage.restype = ctypes.c_int
            lib.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
            lib.proc_listpids.restype = ctypes.c_int
            lib.proc_name.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            lib.proc_name.restype = ctypes.c_int
            lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            lib.proc_pidpath.restype = ctypes.c_int
            lib.mach_host_self.argtypes = []
            lib.mach_host_self.restype = ctypes.c_uint32
            lib.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
            lib.host_statistics.restype = ctypes.c_int
            lib.host_statistics64.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
            lib.host_statistics64.restype = ctypes.c_int
            lib.host_page_size.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
            lib.host_page_size.restype = ctypes.c_int
            lib.sysctlbyname.argtypes = [
                ctypes.c_char_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            lib.sysctlbyname.restype = ctypes.c_int

            tb = self._MachTimebaseInfo()
            if lib.mach_timebase_info(ctypes.byref(tb)) == 0 and tb.denom > 0:
                self._tick_to_sec = (float(tb.numer) / float(tb.denom)) * 1e-9

            mem = ctypes.c_uint64(0)
            sz = ctypes.c_size_t(ctypes.sizeof(mem))
            if lib.sysctlbyname(b"hw.memsize", ctypes.byref(mem), ctypes.byref(sz), None, 0) == 0:
                self._total_ram_bytes = int(mem.value)

            ps = ctypes.c_size_t(0)
            host = lib.mach_host_self()
            if lib.host_page_size(host, ctypes.byref(ps)) == 0 and ps.value > 0:
                self._page_size = int(ps.value)

            self._lib = lib
        except Exception:
            self._lib = None

    @property
    def available(self) -> bool:
        return self._lib is not None

    def read_process(self, pid: int) -> Optional[Dict[str, Any]]:
        if self._lib is None:
            return None
        ti = self._ProcTaskInfo()
        ret = self._lib.proc_pidinfo(int(pid), self.PROC_PIDTASKINFO, 0, ctypes.byref(ti), ctypes.sizeof(ti))
        ri = self._RusageInfoV2()
        rret = self._lib.proc_pid_rusage(int(pid), self.RUSAGE_INFO_V2, ctypes.byref(ri))
        if ret <= 0 and rret != 0:
            return None

        rss_bytes = int(ti.pti_resident_size) if ret > 0 else 0
        if rss_bytes <= 0 and rret == 0:
            rss_bytes = int(ri.ri_resident_size)
        footprint_bytes = int(ri.ri_phys_footprint) if rret == 0 and ri.ri_phys_footprint > 0 else rss_bytes
        if ret > 0:
            cpu_sec = float(ti.pti_total_user + ti.pti_total_system) * self._tick_to_sec
            os_threads = max(0, int(ti.pti_threadnum))
        else:
            cpu_sec = float(ri.ri_user_time + ri.ri_system_time) * self._tick_to_sec
            os_threads = 0

        disk_read = int(ri.ri_diskio_bytesread) if rret == 0 else 0
        disk_write = int(ri.ri_diskio_byteswritten) if rret == 0 else 0
        return {
            "cpu_sec": cpu_sec,
            "rss_bytes": max(0, rss_bytes),
            "footprint_bytes": max(0, footprint_bytes),
            "os_threads": os_threads,
            "disk_read_bytes": max(0, disk_read),
            "disk_write_bytes": max(0, disk_write),
        }

    def list_direct_children(self, ppid: int) -> List[int]:
        if self._lib is None:
            return []
        buf = (ctypes.c_int * 256)()
        nbytes = self._lib.proc_listpids(self.PROC_PPID_ONLY, int(ppid), buf, ctypes.sizeof(buf))
        if nbytes <= 0:
            return []
        count = min(256, nbytes // ctypes.sizeof(ctypes.c_int))
        return [int(buf[i]) for i in range(count) if int(buf[i]) > 0 and int(buf[i]) != int(ppid)]

    def get_proc_name_and_path(self, pid: int) -> Tuple[str, str]:
        if self._lib is None:
            return "", ""
        name_buf = ctypes.create_string_buffer(256)
        nlen = self._lib.proc_name(int(pid), name_buf, 256)
        name = name_buf.value.decode("utf-8", errors="replace").strip() if nlen > 0 else ""

        path_buf = ctypes.create_string_buffer(4096)
        plen = self._lib.proc_pidpath(int(pid), path_buf, 4096)
        exe_path = path_buf.value.decode("utf-8", errors="replace").strip() if plen > 0 else ""

        if not name and exe_path:
            name = os.path.basename(exe_path)
        return name, exe_path

    def read_host_cpu_ticks(self) -> Optional[Tuple[int, int]]:
        """返回 `(busy_ticks, total_ticks)`."""
        if self._lib is None:
            return None
        ticks = (ctypes.c_uint32 * 4)()
        cnt = ctypes.c_uint32(4)
        host = self._lib.mach_host_self()
        kr = self._lib.host_statistics(host, self.HOST_CPU_LOAD_INFO, ticks, ctypes.byref(cnt))
        if kr != 0:
            return None
        user_t, sys_t, idle_t, nice_t = int(ticks[0]), int(ticks[1]), int(ticks[2]), int(ticks[3])
        busy = user_t + sys_t + nice_t
        total = busy + idle_t
        return busy, total

    def read_host_memory(self) -> Tuple[int, int]:
        """返回 `(total_bytes, used_bytes)`."""
        total = self._total_ram_bytes
        if self._lib is None or total <= 0:
            return max(0, total), 0
        vm = self._VmStatistics64()
        cnt = ctypes.c_uint32(ctypes.sizeof(vm) // 4)
        host = self._lib.mach_host_self()
        kr = self._lib.host_statistics64(host, self.HOST_VM_INFO64, ctypes.byref(vm), ctypes.byref(cnt))
        if kr != 0:
            return total, 0
        app_pages = max(0, int(vm.internal_page_count) - int(vm.purgeable_count))
        used = (app_pages + int(vm.wire_count) + int(vm.compressor_page_count)) * self._page_size
        used = max(0, min(total, used))
        return total, used


# =========================================================================
# Windows (Win32) 原生 ctypes 内核探针
# =========================================================================

class _WindowsBackend:
    """Windows 零依赖 kernel32 采样后端（严格 64 位 HANDLE 安全，零 subprocess）."""

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_int32),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    def __init__(self) -> None:
        self._k32: Any = None
        self._get_mem_info: Any = None
        if os.name != "nt":
            return
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
            k32.GetCurrentProcess.argtypes = []
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int
            k32.GetProcessTimes.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            k32.GetProcessTimes.restype = ctypes.c_int
            k32.GetSystemTimes.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            k32.GetSystemTimes.restype = ctypes.c_int
            k32.GlobalMemoryStatusEx.argtypes = [ctypes.c_void_p]
            k32.GlobalMemoryStatusEx.restype = ctypes.c_int
            k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
            k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
            k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.Process32FirstW.restype = ctypes.c_int
            k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.Process32NextW.restype = ctypes.c_int
            if hasattr(k32, "GetProcessIoCounters"):
                k32.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                k32.GetProcessIoCounters.restype = ctypes.c_int
            if hasattr(k32, "QueryFullProcessImageNameW"):
                k32.QueryFullProcessImageNameW.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_uint32,
                    ctypes.c_wchar_p,
                    ctypes.c_void_p,
                ]
                k32.QueryFullProcessImageNameW.restype = ctypes.c_int

            mem_fn = getattr(k32, "K32GetProcessMemoryInfo", None)
            if mem_fn is None:
                try:
                    psapi = ctypes.WinDLL("psapi", use_last_error=True)  # type: ignore[attr-defined]
                    mem_fn = getattr(psapi, "GetProcessMemoryInfo", None)
                except Exception:
                    mem_fn = None
            if mem_fn is not None:
                mem_fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
                mem_fn.restype = ctypes.c_int
            self._get_mem_info = mem_fn
            self._k32 = k32
        except Exception:
            self._k32 = None

    @property
    def available(self) -> bool:
        return self._k32 is not None

    @staticmethod
    def _ft_to_int(ft: Any) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

    def snapshot_process_table(self) -> Tuple[Dict[int, List[Tuple[int, str, int]]], Dict[int, int]]:
        """遍历系统进程表，返回 `(children_by_ppid, threads_by_pid)`."""
        children_by_ppid: Dict[int, List[Tuple[int, str, int]]] = {}
        threads_by_pid: Dict[int, int] = {}
        if self._k32 is None:
            return children_by_ppid, threads_by_pid
        snap = self._k32.CreateToolhelp32Snapshot(self.TH32CS_SNAPPROCESS, 0)
        if not snap or snap == self.INVALID_HANDLE_VALUE:
            return children_by_ppid, threads_by_pid
        try:
            entry = self._PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self._k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                cnt_t = int(entry.cntThreads)
                name = str(entry.szExeFile or "")
                threads_by_pid[pid] = cnt_t
                if pid != ppid:
                    children_by_ppid.setdefault(ppid, []).append((pid, name, cnt_t))
                ok = self._k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            self._k32.CloseHandle(snap)
        return children_by_ppid, threads_by_pid

    def read_process(self, pid: int, *, is_self: bool = False, os_threads: int = 0) -> Optional[Dict[str, Any]]:
        if self._k32 is None:
            return None
        handle = (
            self._k32.GetCurrentProcess()
            if is_self
            else self._k32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        )
        if not handle:
            return None
        try:
            c_ft, e_ft, k_ft, u_ft = self._FILETIME(), self._FILETIME(), self._FILETIME(), self._FILETIME()
            cpu_sec = 0.0
            if self._k32.GetProcessTimes(
                handle,
                ctypes.byref(c_ft),
                ctypes.byref(e_ft),
                ctypes.byref(k_ft),
                ctypes.byref(u_ft),
            ):
                cpu_sec = (self._ft_to_int(k_ft) + self._ft_to_int(u_ft)) * 1e-7

            rss_bytes = 0
            footprint_bytes = 0
            if self._get_mem_info is not None:
                pmc = self._PROCESS_MEMORY_COUNTERS_EX()
                pmc.cb = ctypes.sizeof(pmc)
                if self._get_mem_info(handle, ctypes.byref(pmc), pmc.cb):
                    rss_bytes = int(pmc.WorkingSetSize)
                    footprint_bytes = int(pmc.PrivateUsage or pmc.WorkingSetSize)

            disk_read = 0
            disk_write = 0
            if hasattr(self._k32, "GetProcessIoCounters"):
                io = self._IO_COUNTERS()
                if self._k32.GetProcessIoCounters(handle, ctypes.byref(io)):
                    disk_read = int(io.ReadTransferCount)
                    disk_write = int(io.WriteTransferCount)

            exe_path = ""
            if not is_self and hasattr(self._k32, "QueryFullProcessImageNameW"):
                pbuf = ctypes.create_unicode_buffer(1024)
                plen = ctypes.c_uint32(1024)
                if self._k32.QueryFullProcessImageNameW(handle, 0, pbuf, ctypes.byref(plen)):
                    exe_path = pbuf.value

            return {
                "cpu_sec": cpu_sec,
                "rss_bytes": max(0, rss_bytes),
                "footprint_bytes": max(0, footprint_bytes),
                "os_threads": max(0, int(os_threads)),
                "disk_read_bytes": max(0, disk_read),
                "disk_write_bytes": max(0, disk_write),
                "exe_path": exe_path,
            }
        finally:
            if not is_self:
                self._k32.CloseHandle(handle)

    def read_host_cpu_ticks(self) -> Optional[Tuple[int, int]]:
        if self._k32 is None:
            return None
        idle_ft, kernel_ft, user_ft = self._FILETIME(), self._FILETIME(), self._FILETIME()
        if not self._k32.GetSystemTimes(ctypes.byref(idle_ft), ctypes.byref(kernel_ft), ctypes.byref(user_ft)):
            return None
        idle = self._ft_to_int(idle_ft)
        # Win32 GetSystemTimes 中 kernel 时间包含 idle 时间
        total = self._ft_to_int(kernel_ft) + self._ft_to_int(user_ft)
        busy = max(0, total - idle)
        return busy, total

    def read_host_memory(self) -> Tuple[int, int]:
        if self._k32 is None:
            return 0, 0
        stat = self._MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(stat)
        if not self._k32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return 0, 0
        total = int(stat.ullTotalPhys)
        avail = int(stat.ullAvailPhys)
        used = max(0, min(total, total - avail))
        return total, used


# =========================================================================
# Linux (/proc) 纯文件采样后端
# =========================================================================

class _LinuxBackend:
    """Linux 零依赖 `/proc` 采样后端."""

    def __init__(self) -> None:
        self._available = sys.platform.startswith("linux") and os.path.isdir("/proc/self")
        try:
            self._clk_tck = float(os.sysconf("SC_CLK_TCK")) if hasattr(os, "sysconf") else 100.0
        except Exception:
            self._clk_tck = 100.0
        try:
            self._page_size = int(os.sysconf("SC_PAGE_SIZE")) if hasattr(os, "sysconf") else 4096
        except Exception:
            self._page_size = 4096

    @property
    def available(self) -> bool:
        return self._available

    @staticmethod
    def _parse_stat_file(pid: int) -> Optional[Tuple[str, int, float, int, int]]:
        """返回 `(comm, ppid, cpu_sec_ticks_raw, threads, rss_pages)`."""
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.read().strip()
        except OSError:
            return None
        lp = raw.find("(")
        rp = raw.rfind(")")
        if lp < 0 or rp <= lp:
            return None
        comm = raw[lp + 1 : rp]
        rest = raw[rp + 2 :].split()
        if len(rest) < 22:
            return None
        try:
            ppid = int(rest[1])
            utime = int(rest[11])
            stime = int(rest[12])
            threads = int(rest[17])
            rss_pages = int(rest[21])
            return comm, ppid, float(utime + stime), max(0, threads), max(0, rss_pages)
        except (ValueError, IndexError):
            return None

    def read_process(self, pid: int) -> Optional[Dict[str, Any]]:
        parsed = self._parse_stat_file(pid)
        if parsed is None:
            return None
        comm, _ppid, raw_ticks, threads, rss_pages = parsed
        cpu_sec = raw_ticks / max(1.0, self._clk_tck)
        rss_bytes = rss_pages * self._page_size
        disk_read = 0
        disk_write = 0
        try:
            with open(f"/proc/{pid}/io", "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("read_bytes:"):
                        disk_read = int(line.split(":", 1)[1].strip())
                    elif line.startswith("write_bytes:"):
                        disk_write = int(line.split(":", 1)[1].strip())
        except Exception:
            pass
        exe_path = ""
        try:
            exe_path = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            pass
        return {
            "name": comm,
            "exe_path": exe_path,
            "cpu_sec": cpu_sec,
            "rss_bytes": rss_bytes,
            "footprint_bytes": rss_bytes,
            "os_threads": threads,
            "disk_read_bytes": max(0, disk_read),
            "disk_write_bytes": max(0, disk_write),
        }

    def snapshot_children_map(self) -> Dict[int, List[int]]:
        by_ppid: Dict[int, List[int]] = {}
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                pid = int(entry)
                parsed = self._parse_stat_file(pid)
                if parsed is not None:
                    ppid = parsed[1]
                    if ppid != pid:
                        by_ppid.setdefault(ppid, []).append(pid)
        except OSError:
            pass
        return by_ppid

    def read_host_cpu_ticks(self) -> Optional[Tuple[int, int]]:
        try:
            with open("/proc/stat", "r", encoding="utf-8", errors="replace") as fh:
                first = fh.readline().strip()
            if not first.startswith("cpu "):
                return None
            nums = [int(x) for x in first.split()[1:]]
            if len(nums) < 4:
                return None
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            busy = max(0, total - idle)
            return busy, total
        except Exception:
            return None

    def read_host_memory(self) -> Tuple[int, int]:
        total_kb = 0
        avail_kb = 0
        free_kb = 0
        try:
            with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        total_kb = int(line.split()[1])
                    elif line.startswith("MemAvailable:"):
                        avail_kb = int(line.split()[1])
                    elif line.startswith("MemFree:"):
                        free_kb = int(line.split()[1])
            eff_avail = avail_kb if avail_kb > 0 else free_kb
            total = total_kb * 1024
            used = max(0, total - eff_avail * 1024)
            return total, used
        except Exception:
            return 0, 0


# =========================================================================
# 统一跨平台采样中枢 (SystemResourceSampler)
# =========================================================================

class SystemResourceSampler:
    """线程安全、带 1.5s 缓存与 60 点历史环形缓冲的零依赖系统资源与子进程采样器."""

    def __init__(
        self,
        *,
        cache_ttl_sec: float = 1.5,
        history_size: int = 60,
        max_children: int = 128,
    ) -> None:
        self._lock = threading.Lock()
        self._cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self._max_children = max(8, int(max_children))
        self._history: Deque[Dict[str, Any]] = collections.deque(maxlen=max(10, int(history_size)))
        self._last_sample_mono: float = 0.0
        self._last_snapshot: Optional[Dict[str, Any]] = None
        self._last_sample_key: Optional[Tuple[frozenset, frozenset, bool]] = None

        self._prev_pid_cpu: Dict[int, Tuple[float, float]] = {}
        self._prev_host_cpu: Optional[Tuple[int, int]] = None

        self._darwin: Optional[_DarwinBackend] = _DarwinBackend() if sys.platform == "darwin" else None
        self._windows: Optional[_WindowsBackend] = _WindowsBackend() if os.name == "nt" else None
        self._linux: Optional[_LinuxBackend] = _LinuxBackend() if sys.platform.startswith("linux") else None

    def _compute_cpu_percents(
        self,
        pid: int,
        now_mono: float,
        cpu_sec: float,
        cpu_count: int,
    ) -> Tuple[float, float]:
        """基于上次采样差值计算 `(normalized_cpu_pct, raw_cpu_pct)`."""
        prev = self._prev_pid_cpu.get(pid)
        if prev is None:
            self._prev_pid_cpu[pid] = (now_mono, cpu_sec)
            return 0.0, 0.0
        prev_mono, prev_cpu = prev
        dt = now_mono - prev_mono
        if dt < 0.02:
            return 0.0, 0.0
        self._prev_pid_cpu[pid] = (now_mono, cpu_sec)
        delta_cpu = max(0.0, cpu_sec - prev_cpu)
        raw_pct = min(float(cpu_count) * 100.0, (delta_cpu / dt) * 100.0)
        norm_pct = min(100.0, raw_pct / float(max(1, cpu_count)))
        return round(norm_pct, 1), round(raw_pct, 1)

    def _compute_host_cpu_percent(self, ticks: Optional[Tuple[int, int]]) -> float:
        if ticks is None:
            return 0.0
        busy, total = ticks
        prev = self._prev_host_cpu
        self._prev_host_cpu = (busy, total)
        if prev is None:
            return 0.0
        d_total = total - prev[1]
        d_busy = max(0, busy - prev[0])
        if d_total <= 0:
            return 0.0
        return round(min(100.0, max(0.0, (d_busy / float(d_total)) * 100.0)), 1)

    @staticmethod
    def _fallback_self_stats() -> Dict[str, Any]:
        cpu_sec = time.process_time()
        rss_bytes = 0
        if _posix_resource is not None:
            try:
                ru = _posix_resource.getrusage(_posix_resource.RUSAGE_SELF)
                cpu_sec = float(ru.ru_utime) + float(ru.ru_stime)
                # macOS ru_maxrss 为 bytes，Linux 为 KiB
                rss_bytes = int(ru.ru_maxrss) if sys.platform == "darwin" else int(ru.ru_maxrss) * 1024
            except Exception:
                pass
        return {
            "cpu_sec": max(0.0, cpu_sec),
            "rss_bytes": max(0, rss_bytes),
            "footprint_bytes": max(0, rss_bytes),
            "os_threads": threading.active_count(),
            "disk_read_bytes": 0,
            "disk_write_bytes": 0,
        }

    def _collect_platform_raw(
        self,
        self_pid: int,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Optional[Tuple[int, int]], Tuple[int, int]]:
        """采集 `(self_raw, descendant_raw_list, host_cpu_ticks, host_mem_total_used)`."""
        if self._darwin is not None and self._darwin.available:
            self_raw = self._darwin.read_process(self_pid) or self._fallback_self_stats()
            descendants: List[Dict[str, Any]] = []
            visited: Set[int] = {self_pid}
            queue: Deque[Tuple[int, int]] = collections.deque([(self_pid, 0)])
            while queue and len(descendants) < self._max_children:
                parent_pid, depth = queue.popleft()
                if depth >= 6:
                    continue
                for cpid in self._darwin.list_direct_children(parent_pid):
                    if cpid in visited or len(descendants) >= self._max_children:
                        continue
                    visited.add(cpid)
                    cinfo = self._darwin.read_process(cpid)
                    cname, cpath = self._darwin.get_proc_name_and_path(cpid)
                    if cinfo is None and not cname:
                        continue
                    descendants.append(
                        {
                            "pid": cpid,
                            "ppid": parent_pid,
                            "name": cname or f"pid-{cpid}",
                            "exe_path": cpath,
                            "cpu_sec": float((cinfo or {}).get("cpu_sec", 0.0)),
                            "rss_bytes": int((cinfo or {}).get("rss_bytes", 0)),
                            "footprint_bytes": int((cinfo or {}).get("footprint_bytes", 0)),
                            "os_threads": int((cinfo or {}).get("os_threads", 0)),
                        }
                    )
                    queue.append((cpid, depth + 1))
            host_ticks = self._darwin.read_host_cpu_ticks()
            host_mem = self._darwin.read_host_memory()
            return self_raw, descendants, host_ticks, host_mem

        if self._windows is not None and self._windows.available:
            by_ppid, threads_by_pid = self._windows.snapshot_process_table()
            self_threads = threads_by_pid.get(self_pid, threading.active_count())
            self_raw = (
                self._windows.read_process(self_pid, is_self=True, os_threads=self_threads)
                or self._fallback_self_stats()
            )
            descendants = []
            visited = {self_pid}
            queue = collections.deque([(self_pid, 0)])
            while queue and len(descendants) < self._max_children:
                parent_pid, depth = queue.popleft()
                if depth >= 6:
                    continue
                for cpid, cname, cthreads in by_ppid.get(parent_pid, ()):
                    if cpid in visited or len(descendants) >= self._max_children:
                        continue
                    visited.add(cpid)
                    cinfo = self._windows.read_process(cpid, is_self=False, os_threads=cthreads) or {}
                    descendants.append(
                        {
                            "pid": cpid,
                            "ppid": parent_pid,
                            "name": cname or f"pid-{cpid}",
                            "exe_path": str(cinfo.get("exe_path") or ""),
                            "cpu_sec": float(cinfo.get("cpu_sec", 0.0)),
                            "rss_bytes": int(cinfo.get("rss_bytes", 0)),
                            "footprint_bytes": int(cinfo.get("footprint_bytes", 0)),
                            "os_threads": int(cinfo.get("os_threads", cthreads)),
                        }
                    )
                    queue.append((cpid, depth + 1))
            host_ticks = self._windows.read_host_cpu_ticks()
            host_mem = self._windows.read_host_memory()
            return self_raw, descendants, host_ticks, host_mem

        if self._linux is not None and self._linux.available:
            self_raw = self._linux.read_process(self_pid) or self._fallback_self_stats()
            by_ppid_l = self._linux.snapshot_children_map()
            descendants = []
            visited = {self_pid}
            queue = collections.deque([(self_pid, 0)])
            while queue and len(descendants) < self._max_children:
                parent_pid, depth = queue.popleft()
                if depth >= 6:
                    continue
                for cpid in by_ppid_l.get(parent_pid, ()):
                    if cpid in visited or len(descendants) >= self._max_children:
                        continue
                    visited.add(cpid)
                    cinfo = self._linux.read_process(cpid)
                    if cinfo is None:
                        continue
                    descendants.append(
                        {
                            "pid": cpid,
                            "ppid": parent_pid,
                            "name": str(cinfo.get("name") or f"pid-{cpid}"),
                            "exe_path": str(cinfo.get("exe_path") or ""),
                            "cpu_sec": float(cinfo.get("cpu_sec", 0.0)),
                            "rss_bytes": int(cinfo.get("rss_bytes", 0)),
                            "footprint_bytes": int(cinfo.get("footprint_bytes", 0)),
                            "os_threads": int(cinfo.get("os_threads", 0)),
                        }
                    )
                    queue.append((cpid, depth + 1))
            host_ticks = self._linux.read_host_cpu_ticks()
            host_mem = self._linux.read_host_memory()
            return self_raw, descendants, host_ticks, host_mem

        return self._fallback_self_stats(), [], None, (0, 0)

    def get_history(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._history]

    def sample(
        self,
        *,
        force: bool = False,
        benign_pids: Optional[Iterable[int]] = None,
        vcs_pids: Optional[Iterable[int]] = None,
        vcs_active: bool = False,
        record_history: bool = True,
    ) -> Dict[str, Any]:
        """返回完整系统资源、当前进程、子进程树与趋势历史快照（默认 1.5s 缓存，分类输入变化自动失效）."""
        now_mono = time.monotonic()
        with self._lock:
            eff_benign: Set[int] = get_global_benign_pids()
            if benign_pids:
                for p in benign_pids:
                    try:
                        eff_benign.add(int(p))
                    except (TypeError, ValueError):
                        pass
            eff_vcs: Set[int] = set()
            if vcs_pids:
                for p in vcs_pids:
                    try:
                        eff_vcs.add(int(p))
                    except (TypeError, ValueError):
                        pass
            sample_key = (frozenset(eff_benign), frozenset(eff_vcs), bool(vcs_active))

            if (
                not force
                and self._last_snapshot is not None
                and self._last_sample_key == sample_key
                and (now_mono - self._last_sample_mono) < self._cache_ttl_sec
            ):
                snap = dict(self._last_snapshot)
                snap["children"] = [dict(c) for c in self._last_snapshot["children"]]
                snap["process"] = dict(self._last_snapshot["process"])
                snap["aggregate"] = dict(self._last_snapshot["aggregate"])
                snap["host"] = dict(self._last_snapshot["host"])
                snap["history"] = [dict(h) for h in self._history]
                return snap

            self_pid = os.getpid()
            cpu_count = max(1, int(os.cpu_count() or 1))

            self_raw, descendants_raw, host_ticks, host_mem = self._collect_platform_raw(self_pid)

            self_cpu_norm, self_cpu_raw = self._compute_cpu_percents(
                self_pid, now_mono, float(self_raw.get("cpu_sec", 0.0)), cpu_count
            )
            self_rss = max(0, int(self_raw.get("rss_bytes", 0)))
            self_footprint = max(0, int(self_raw.get("footprint_bytes", self_rss)))
            py_threads = threading.active_count()
            os_threads = max(py_threads, int(self_raw.get("os_threads", 0)))

            alive_pids: Set[int] = {self_pid}
            role_by_pid: Dict[int, str] = {}
            children_out: List[Dict[str, Any]] = []

            agg_cpu_norm = self_cpu_norm
            agg_rss = self_rss
            agg_footprint = self_footprint
            worker_child_count = 0

            for child in descendants_raw:
                cpid = int(child["pid"])
                cppid = int(child["ppid"])
                alive_pids.add(cpid)
                cname = str(child.get("name") or f"pid-{cpid}")
                raw_path = str(child.get("exe_path") or "")
                inherited_role = role_by_pid.get(cppid)
                role, blocking = classify_child_process(
                    cpid,
                    cname,
                    raw_path,
                    benign_pids=eff_benign,
                    vcs_pids=eff_vcs,
                    vcs_active=vcs_active,
                    inherited_role=inherited_role,
                )
                role_by_pid[cpid] = role
                c_cpu_norm, _c_cpu_raw = self._compute_cpu_percents(
                    cpid, now_mono, float(child.get("cpu_sec", 0.0)), cpu_count
                )
                c_rss = max(0, int(child.get("rss_bytes", 0)))
                c_fp = max(0, int(child.get("footprint_bytes", c_rss)))
                c_threads = max(0, int(child.get("os_threads", 0)))
                safe_path = redact_private_storage_paths(raw_path) if raw_path else ""

                if blocking:
                    worker_child_count += 1
                if role != "browser":
                    agg_cpu_norm += c_cpu_norm
                    agg_rss += c_rss
                    agg_footprint += c_fp

                children_out.append(
                    {
                        "pid": cpid,
                        "ppid": cppid,
                        "name": cname,
                        "exe_path": safe_path,
                        "cpu_percent": c_cpu_norm,
                        "rss_bytes": c_rss,
                        "os_threads": c_threads,
                        "role": role,
                        "blocking": blocking,
                    }
                )

            # 清理已退出 PID 的 CPU 差值缓存，防止长期运行内存缓慢增长
            stale_pids = [p for p in self._prev_pid_cpu if p not in alive_pids]
            for sp in stale_pids:
                self._prev_pid_cpu.pop(sp, None)

            host_cpu = self._compute_host_cpu_percent(host_ticks)
            mem_total, mem_used = int(host_mem[0]), int(host_mem[1])
            mem_pct = round(min(100.0, (mem_used / float(mem_total)) * 100.0), 1) if mem_total > 0 else 0.0
            eff_agg_cpu = round(min(100.0, agg_cpu_norm), 1)

            hist_point = {
                "ts": int(time.time() * 1000),
                "app_cpu": eff_agg_cpu,
                "app_rss_mb": round(agg_rss / (1024.0 * 1024.0), 1),
                "host_cpu": host_cpu,
            }
            if record_history:
                self._history.append(hist_point)

            snapshot: Dict[str, Any] = {
                "sampled_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "platform": sys.platform,
                "cpu_count": cpu_count,
                "process": {
                    "pid": self_pid,
                    "cpu_percent": self_cpu_norm,
                    "cpu_raw_percent": self_cpu_raw,
                    "rss_bytes": self_rss,
                    "footprint_bytes": self_footprint,
                    "os_threads": os_threads,
                    "python_threads": py_threads,
                    "disk_read_bytes": max(0, int(self_raw.get("disk_read_bytes", 0))),
                    "disk_write_bytes": max(0, int(self_raw.get("disk_write_bytes", 0))),
                },
                "children": children_out,
                "aggregate": {
                    "cpu_percent": eff_agg_cpu,
                    "rss_bytes": agg_rss,
                    "footprint_bytes": agg_footprint,
                    "worker_child_count": worker_child_count,
                    "total_child_count": len(children_out),
                },
                "host": {
                    "cpu_percent": host_cpu,
                    "memory_total_bytes": mem_total,
                    "memory_used_bytes": mem_used,
                    "memory_percent": mem_pct,
                },
                "history": [dict(h) for h in self._history],
            }
            self._last_sample_mono = now_mono
            self._last_sample_key = sample_key
            self._last_snapshot = snapshot

            return {
                **snapshot,
                "process": dict(snapshot["process"]),
                "children": [dict(c) for c in snapshot["children"]],
                "aggregate": dict(snapshot["aggregate"]),
                "host": dict(snapshot["host"]),
                "history": [dict(h) for h in self._history],
            }
