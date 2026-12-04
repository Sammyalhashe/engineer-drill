from __future__ import annotations

import os
import signal
import subprocess
import threading
from pathlib import Path

from .config import DrillError


class CommandRunner:
    """Own child processes so closing a session cancels outstanding work."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._processes: set[subprocess.Popen] = set()

    @staticmethod
    def _kill(process: subprocess.Popen) -> None:
        try:
            # Include helpers (SSH, credential helpers, agent wrappers), not just
            # the immediate child. The supported platforms are all Unix.
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # macOS reports EPERM when the group holds only unreaped zombies,
            # e.g. on a second cancel after the first already killed it.
            pass

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            for process in self._processes:
                self._kill(process)

    def check_active(self) -> None:
        if self._cancelled.is_set():
            raise DrillError("Session closed")

    def run(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        input: str | None = None,
        timeout: int = 90,
        env: dict | None = None,
    ) -> subprocess.CompletedProcess:
        with self._lock:
            self.check_active()
            process = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            self._processes.add(process)
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except BaseException:
            self._kill(process)
            process.communicate()
            raise
        finally:
            with self._lock:
                self._processes.discard(process)
        self.check_active()
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
