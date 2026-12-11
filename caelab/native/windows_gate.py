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
    for step in batch["steps"]:
        stdout, stderr, output = (Path(step[key]) for key in ("stdout", "stderr", "output"))
        limits = {stdout: batch["log_limit"], stderr: batch["log_limit"], output: batch["output_limit"]}
        try:
            with stdout.open("wb") as out, stderr.open("wb") as err:
                process = subprocess.Popen(
                    step["argv"], cwd=step["cwd"], stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                    env=environment, shell=False,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                oversized = None
                while process.poll() is None:
                    oversized = _oversized_output(limits)
                    if oversized is not None:
                        process.kill()
                        break
                    time.sleep(.025)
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
