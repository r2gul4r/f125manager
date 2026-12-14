"""Verify the one-click launcher's runtime marker against a live Windows process."""

import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path


def process_identity(pid):
    if os.name != "nt":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        return None
    handle = wintypes.HANDLE(handle)
    try:
        if kernel.WaitForSingleObject(handle, 0) != 258:  # WAIT_TIMEOUT means still running.
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        name = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(name))
        if (not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
                or not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))):
            return None
        return ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime, name.value)
    finally:
        kernel.CloseHandle(handle)


def marker_owner(path, identify=process_identity):
    try:
        with path.open("rb") as source:
            content = source.read(4097)
        if len(content) > 4096:
            return None
        data = json.loads(content)
        if not isinstance(data, dict) or data.get("version") != 1:
            return None
        pid = data["pid"]
        if type(pid) is not int or not 0 < pid < 2**32:
            return None
        stamp = data["startFileTime"]
        if type(stamp) not in (int, str) or not str(stamp).isascii() or not str(stamp).isdecimal():
            return None
        start = int(stamp)
        exe = Path(data["exe"])
        if not exe.is_absolute() or exe.name.lower() not in {"swofty.exe", "swofty-ko.exe", "swofty-cli.exe"}:
            return None
        actual = identify(pid)
        if actual and start == actual[0] and os.path.normcase(str(exe)) == os.path.normcase(actual[1]):
            return (pid, start, os.path.normcase(str(exe)))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return None

def steam_bridge_owner():
    """Read the launcher's marker; only the initialized game DLL publishes slot 3."""
    if os.name != "nt":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenFileMappingW.restype = wintypes.HANDLE
    kernel.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    kernel.MapViewOfFile.restype = ctypes.c_void_p
    handle = kernel.OpenFileMappingW(4, False, r"Local\F125ManagerDirectInputProbe")
    if not handle:
        return None
    try:
        ptr = kernel.MapViewOfFile(handle, 4, 0, 0, 16)
        if not ptr:
            return None
        try:
            attach, called, magic, ready = (ctypes.c_uint32 * 4).from_address(ptr)
        finally:
            kernel.UnmapViewOfFile(ctypes.c_void_p(ptr))
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))
    if magic == 0x46313235 and ready and attach == called == ready:
        info = process_identity(ready)
        if info and Path(info[1]).name.lower() == "f1_25.exe":
            return ("steam", ready, info[0])
    return None
