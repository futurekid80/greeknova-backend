"""Dec 7 2026: run the Option Strike Stealth persist tick in its OWN process.

Why: the tick scans all three windows (5-min / hourly / EOD) every 5 minutes and is CPU heavy. Running it as a
thread inside the web server froze every request for ~30s at each tick (the Pulse "Couldn't load live index data"
error). In a separate process the web server keeps answering while the scan runs. Nothing changes for members:
same scans, same saved rows, same 5-minute cadence, same in-memory cache warm-up in the web process.

How: the web process starts `python -m services.stealth_worker <fd>` and reads one JSON line per finished window
from a pipe. The child saves the rows to Supabase itself; the web process only receives each window's full result
to warm its cache (exactly what on_full did before).
"""
import json
import os
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)


def _child_main(fd: int) -> None:
    """Runs inside the child process."""
    out_pipe = os.fdopen(fd, "w", buffering=1)

    def _send(obj):
        out_pipe.write(json.dumps(obj, default=str) + "\n")
        out_pipe.flush()

    try:
        from utils.db import get_supabase
        from services.option_stealth_buildup import run_persist_tick

        def _on_full(window, full):
            _send({"kind": "full", "window": window, "full": full})

        out = run_persist_tick(get_supabase(), on_full=_on_full)
        _send({"kind": "done", "out": out})
    except Exception as e:  # noqa: BLE001
        _send({"kind": "error", "error": str(e)})
        raise
    finally:
        try:
            out_pipe.close()
        except Exception:
            pass


def run_persist_tick_isolated(on_full=None, timeout: int = 240):
    """Run the persist tick in a child process. Returns the same dict run_persist_tick returns, or
    None if the child could not be started (caller may then fall back to the in-process path)."""
    r_fd, w_fd = os.pipe()
    cmd = [sys.executable, "-m", "services.stealth_worker", str(w_fd)]
    nice = shutil.which("nice")
    if nice:
        cmd = [nice, "-n", "5"] + cmd   # lower priority so the web server always gets CPU first
    try:
        proc = subprocess.Popen(cmd, cwd=_ROOT, pass_fds=[w_fd])
    except Exception as e:  # noqa: BLE001
        os.close(r_fd)
        os.close(w_fd)
        print(f"[OptionStealth] could not start worker process: {e}")
        return None
    os.close(w_fd)  # parent keeps only the read end
    reader = os.fdopen(r_fd, "r")
    deadline = time.time() + timeout
    result = {"error": "worker ended without a result"}
    try:
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                proc.kill()
                result = {"error": f"worker timed out after {timeout}s"}
                break
            ready, _, _ = select.select([reader], [], [], min(remaining, 5))
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = reader.readline()
            if not line:   # child closed the pipe
                break
            try:
                msg = json.loads(line)
            except Exception:
                continue
            kind = msg.get("kind")
            if kind == "full" and on_full:
                try:
                    on_full(msg["window"], msg["full"])
                except Exception as e:  # noqa: BLE001
                    print(f"[OptionStealth] on_full hook failed for {msg.get('window')}: {e}")
            elif kind == "done":
                result = msg.get("out", {})
                break
            elif kind == "error":
                result = {"error": msg.get("error")}
                break
    finally:
        try:
            reader.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=20)
        except Exception:
            proc.kill()
    return result


if __name__ == "__main__":
    _child_main(int(sys.argv[1]))
