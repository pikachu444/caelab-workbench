"""Owned release gate and bundle-isolated external launch; no Qt imports."""

from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
import sys
import time

if __package__ in (None, ""):
    # Source launches keep the solver's cwd, so resolve this checkout explicitly.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from caelab.process_entry import external_environment


_CREATE_SUSPENDED = 0x00000004


def _resume_owned_windows_process(process):
    # Popen closes the initial thread handle. Resume only after assigning the
    # suspended process to the Job Object, so it cannot spawn an unowned child.
    import ctypes as c
    from ctypes import wintypes as w

    resume = c.WinDLL("ntdll").NtResumeProcess
    resume.argtypes, resume.restype = [w.HANDLE], c.c_long
    status = resume(w.HANDLE(int(process._handle)))
    if status < 0:
        raise OSError(f"Could not resume converter (NTSTATUS {status & 0xffffffff:#010x})")


class _WindowsRunGroup:
    """Kernel Job ownership, with solver release gated until assignment succeeds."""
    def __init__(self, process):
        import ctypes as c
        from ctypes import wintypes as w
        # Structure layouts follow the Windows SDK JOBOBJECT_* definitions.
        class Limits(c.Structure):
            _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
                        ("minimum", c.c_size_t), ("maximum", c.c_size_t), ("active", w.DWORD),
                        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class Extended(c.Structure):
            _fields_ = [("limits", Limits), ("io", c.c_ulonglong * 6), ("memory", c.c_size_t * 4)]
        class Accounting(c.Structure):
            _fields_ = [("times", c.c_longlong * 4), ("page_faults", w.DWORD), ("total", w.DWORD),
                        ("active", w.DWORD), ("terminated", w.DWORD)]
        self._accounting = Accounting()
        self.api = c.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes, self.api.CreateJobObjectW.restype = [w.LPVOID, w.LPCWSTR], w.HANDLE
        self.api.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
        self.api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.api.CloseHandle.argtypes = [w.HANDLE]
        self.api.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        self.api.QueryInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, w.LPVOID]
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        try:
            information = Extended()
            self._information = information
            information.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.api.SetInformationJobObject(self.handle, 9, c.byref(information), c.sizeof(information)):
                raise c.WinError(c.get_last_error())
            if not self.api.AssignProcessToJobObject(self.handle, w.HANDLE(int(process._handle))):
                raise c.WinError(c.get_last_error())
        except Exception:
            self.close()
            raise

    def disown(self):
        """Keep a successfully opened external GUI alive after this owner exits."""
        import ctypes as c
        self._information.limits.flags = 0
        if not self.api.SetInformationJobObject(self.handle, 9, c.byref(self._information),
                                               c.sizeof(self._information)):
            raise c.WinError(c.get_last_error())
        self.close()

    def terminate(self):
        # Explicit termination also covers failure after disown cleared limits.
        if self.handle and not self.api.TerminateJobObject(self.handle, 126):
            import ctypes as c
            raise c.WinError(c.get_last_error())
        self.close()

    def active(self):
        import ctypes as c

        info = self._accounting
        if not self.api.QueryInformationJobObject(self.handle, 1, c.byref(info), c.sizeof(info), None):
            raise c.WinError(c.get_last_error())
        return info.active

    def finish(self, *, grace, timeout):
        import ctypes as c

        deadline = time.monotonic() + grace
        while self.active() and time.monotonic() < deadline:
            time.sleep(.025)
        if self.active():
            if not self.api.TerminateJobObject(self.handle, 126):
                raise c.WinError(c.get_last_error())
            deadline = time.monotonic() + timeout
            while self.active():
                if time.monotonic() >= deadline:
                    raise TimeoutError("converter Job Object still has active descendants")
                time.sleep(.025)
        self.close()

    def close(self):
        if self.handle:
            if not self.api.CloseHandle(self.handle):
                raise OSError("Windows Job handle 종료를 확인하지 못했습니다.")
            self.handle = None


def _oversized_output(limits):
    for path, limit in limits.items():
        with suppress(FileNotFoundError):
            if path.stat().st_size > limit:
                return path
    return None


def _batch(manifest, environment):
    """Execute native converters in the gate's existing owned process tree."""
    path = Path(manifest)
    batch = json.loads(path.read_text(encoding="utf-8"))
    results = []
    windows = os.name == "nt"
    for step in batch["steps"]:
        stdout, stderr, output = (Path(step[key]) for key in ("stdout", "stderr", "output"))
        limits = {stdout: batch["log_limit"], stderr: batch["log_limit"], output: batch["output_limit"]}
        try:
            with stdout.open("wb") as out, stderr.open("wb") as err:
                process = subprocess.Popen(
                    step["argv"], cwd=step["cwd"], stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                    env=environment, shell=False,
                    creationflags=(subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED) if windows else 0,
                )
                group = None
                oversized = None
                try:
                    if windows:
                        # A nested job owns this step without leaving the batch's job.
                        group = _WindowsRunGroup(process)
                        _resume_owned_windows_process(process)
                    # After a successful exit, descendants may still be writing:
                    # wait for the nested job to empty (the owning worker still
                    # enforces cancellation and the deadline). After a failed
                    # exit, stop the rest of the tree at once and move on.
                    def running():
                        if process.poll() is None:
                            return True
                        return group is not None and process.returncode == 0 and group.active()

                    while running():
                        oversized = _oversized_output(limits)
                        if oversized is not None:
                            if group is None:
                                process.kill()
                            break
                        time.sleep(.025)
                finally:
                    if windows:
                        try:
                            if group is None:
                                process.kill()
                                process.wait(timeout=5)
                            elif oversized is not None or process.returncode not in (None, 0):
                                group.finish(grace=0, timeout=5)
                            else:
                                group.close()
                        except (OSError, subprocess.TimeoutExpired) as exc:
                            raise RuntimeError("converter process tree could not be stopped") from exc
                returncode = process.wait()
            oversized = oversized or _oversized_output(limits)
            if oversized is None:
                results.append({"returncode": returncode})
            else:
                results.append({"code": "INVALID_DATASET",
                                "error": f"{oversized.name}: converter exceeded the file size limit"})
        except (OSError, ValueError) as error:
            results.append({"error": str(error)})
    path.with_suffix(".receipt.json").write_text(json.dumps(results), encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) not in (3, 4, 5):
        return 2
    gate, payload, log_path = args[:3]
    acknowledgement = Path(args[3]) if len(args) >= 4 else None
    stderr_path = Path(args[4]) if len(args) == 5 else None
    acknowledged = False

    def acknowledge(receipt):
        nonlocal acknowledged
        if acknowledgement is not None and not acknowledged:
            temporary = acknowledgement.with_suffix('.tmp')
            temporary.write_text(json.dumps(receipt, ensure_ascii=False), encoding='utf-8')
            temporary.replace(acknowledgement)
            acknowledged = True
    try:
        command = json.loads(payload)
        batch = command.get("converter_batch") if isinstance(command, dict) else None
        if not isinstance(batch, str) and (
            not isinstance(command, list) or not command or any(not isinstance(arg, str) or "\0" in arg for arg in command)
        ):
            return 2
    except (TypeError, ValueError):
        return 2
    if gate != "-":
        deadline = time.monotonic() + 30
        while not Path(gate).exists():
            if time.monotonic() > deadline:
                return 125
            time.sleep(.02)

    output = error_output = None
    try:
        environment = external_environment()
        if os.name == "nt" and (stderr_path is not None or getattr(sys, "frozen", False)):
            import ctypes
            # The bootloader installed a bundle directory. Restore default
            # searching in this gate only; the GUI parent's DLL state is intact.
            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
            api.SetDllDirectoryW.restype = ctypes.c_int
            if not api.SetDllDirectoryW(None):
                raise ctypes.WinError(ctypes.get_last_error())
        if log_path != "-":
            output = Path(log_path).open("ab", buffering=0)
        if stderr_path is not None:
            error_output = stderr_path.open("ab", buffering=0)
        if batch is not None:
            acknowledge({"started": True, "pid": os.getpid()})
            return _batch(batch, environment)
        stdout = subprocess.DEVNULL if acknowledgement is not None and output is None else output
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=error_output if stderr_path is not None else subprocess.STDOUT,
                                   env=environment, shell=False,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if acknowledgement is not None:
            acknowledge({'started': True, 'pid': process.pid})
        return process.wait()
    except (OSError, ValueError) as error:
        detail = f"{type(error).__name__}: {error}"
        acknowledge({'started': False, 'error': detail[:900]})
        diagnostic = error_output if stderr_path is not None else output
        if diagnostic is not None:
            diagnostic.write(f"External launch failed: {detail}\n".encode("utf-8", errors="replace"))
        return 126
    finally:
        if output is not None:
            output.close()
        if error_output is not None:
            error_output.close()


if __name__ == "__main__":
    raise SystemExit(main())
