"""Windows child launcher. Run directly so it never imports the agent."""

import ctypes as ct
from ctypes import wintypes as w
import subprocess
import sys


class _BasicLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_int64), ("job_time", ct.c_int64),
        ("flags", w.DWORD), ("min_working_set", ct.c_size_t), ("max_working_set", ct.c_size_t),
        ("active_process_limit", w.DWORD), ("affinity", ct.c_size_t),
        ("priority_class", w.DWORD), ("scheduling_class", w.DWORD),
    ]


class _ExtendedLimits(ct.Structure):
    _fields_ = [
        ("basic", _BasicLimits), ("io_counters", ct.c_uint64 * 6),
        ("process_memory", ct.c_size_t), ("job_memory", ct.c_size_t),
        ("peak_process_memory", ct.c_size_t), ("peak_job_memory", ct.c_size_t),
    ]


def main() -> int:
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (ct.c_void_p, w.LPCWSTR)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = (w.HANDLE, ct.c_int, ct.c_void_p, w.DWORD)
    kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    limits = _ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = kernel.CreateJobObjectW(None, None)
    try:
        if not job or not kernel.SetInformationJobObject(job, 9, ct.byref(limits), ct.sizeof(limits)):
            raise ct.WinError(ct.get_last_error())
        if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
            raise ct.WinError(ct.get_last_error())
        # The supervisor owns the non-inherited handle until exit, which also releases its children.
        return subprocess.run(sys.argv[1:], stdin=subprocess.DEVNULL, check=False).returncode
    except OSError as error:
        print(f"Bash launcher failed: {error.strerror or 'Windows process setup failed'}", file=sys.stderr)
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
