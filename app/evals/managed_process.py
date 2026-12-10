"""Own a local worker's entire process tree for recoverable evaluation attempts."""

from contextlib import contextmanager
import os
import runpy
import signal
import subprocess
import sys
from time import monotonic, sleep


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def _win(name, result, *arguments):
        function = getattr(kernel, name)
        function.restype = result
        function.argtypes = arguments
        return function

    create_job = _win("CreateJobObjectW", wintypes.HANDLE, wintypes.LPVOID, wintypes.LPCWSTR)
    set_job = _win("SetInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
                   wintypes.LPVOID, wintypes.DWORD)
    assign_job = _win("AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
    terminate_job = _win("TerminateJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    query_job = _win("QueryInformationJobObject", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
                     wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID)
    close_handle = _win("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    open_process = _win("OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_job = _win("OpenJobObjectW", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    wait_process = _win("WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)

    class BasicLimits(ctypes.Structure):
        _fields_ = [("user_process_time", ctypes.c_longlong), ("user_job_time", ctypes.c_longlong),
                    ("limit_flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counts", ctypes.c_ulonglong * 6),
                    ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

    class Accounting(ctypes.Structure):
        _fields_ = [("times", ctypes.c_longlong * 4), ("page_faults", wintypes.DWORD),
                    ("total_processes", wintypes.DWORD), ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]


def _checked(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


@contextmanager
def _job(group):
    if os.name != "nt":
        yield None
        return
    handle = _checked(create_job(None, f"Local\\OrderFlow-CE-{group}"))
    try:
        limits = ExtendedLimits()
        limits.basic.limit_flags = 0x2000  # KILL_ON_JOB_CLOSE
        _checked(set_job(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        yield handle
    finally:
        close_handle(handle)


def stopped(pid, group=None):
    if os.name == "nt":
        if group is not None:
            job = open_job(4, False, f"Local\\OrderFlow-CE-{group}")
            if job:
                try:
                    if not _tree_empty(job, pid):
                        return False
                finally:
                    close_handle(job)
            elif ctypes.get_last_error() != 2:
                return False
        handle = open_process(0x100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 87  # no such process
        try:
            return wait_process(handle, 0) == 0
        finally:
            close_handle(handle)
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def _tree_empty(handle, pid):
    if handle is None:
        return stopped(pid)
    info = Accounting()
    _checked(query_job(handle, 1, ctypes.byref(info), ctypes.sizeof(info), None))
    return info.active == 0


def _stop_tree(handle, child):
    if not _tree_empty(handle, child.pid):
        if handle is not None:
            _checked(terminate_job(handle, 124))
        else:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    child.wait(timeout=8)
    end = monotonic() + 8
    while not _tree_empty(handle, child.pid) and monotonic() < end:
        sleep(0.05)
    return _tree_empty(handle, child.pid)


BOOTSTRAP = "from app.evals.managed_process import bootstrap; bootstrap()"


def execute(command, *, project, environment, stream, timeout, group, record_start):
    invocation = [sys.executable, "-X", "utf8", "-B", "-c", BOOTSTRAP, *command]
    with _job(group) as handle:
        child = subprocess.Popen(invocation, cwd=project, env=environment, stdout=stream, stderr=subprocess.STDOUT,
                                 stdin=subprocess.PIPE, start_new_session=os.name != "nt")
        try:
            if handle is not None:
                _checked(assign_job(handle, child._handle))
            record_start(child.pid)
            child.stdin.write(b"1")
            child.stdin.close()
        except BaseException:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=8)
            raise
        timed_out = False
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        except BaseException:
            _stop_tree(handle, child)
            raise
        empty = _stop_tree(handle, child)
        return child.returncode, timed_out, empty


def bootstrap():
    # The child may start only after its containment and durable launch record exist.
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit(125)
    program, *arguments = sys.argv[1:]
    if program == "-m":
        module, *arguments = arguments
        sys.argv = [module, *arguments]
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    elif program == "-c":
        code, *arguments = arguments
        sys.argv = ["-c", *arguments]
        exec(compile(code, "<evaluation worker>", "exec"), {"__name__": "__main__"})
    else:
        sys.argv = [program, *arguments]
        sys.path.insert(0, os.path.dirname(os.path.abspath(program)))
        runpy.run_path(program, run_name="__main__")
