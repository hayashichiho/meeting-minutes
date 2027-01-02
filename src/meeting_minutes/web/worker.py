"""Manage the background CLI worker alongside the local Web server."""

import os
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from subprocess import Popen, TimeoutExpired


@contextmanager
def local_worker() -> Iterator[Popen]:
    with Popen(
        [sys.executable, "-m", "meeting_minutes.pipeline", "watch", "--local", "--connect"],
        start_new_session=True,
    ) as worker:
        try:
            yield worker
        finally:
            if worker.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(worker.pid, signal.SIGINT)
                try:
                    worker.wait(timeout=10)
                except TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(worker.pid, signal.SIGKILL)
                    worker.wait()
