"""Shared handling for media child processes that run while a job stays cancellable."""

from __future__ import annotations

import subprocess
import threading
from typing import IO

# Enough for any error detail we show; the rest of a noisy decoder log is noise.
OUTPUT_TAIL_BYTES = 1024 * 1024


class TailReader:
    """Drain a child's pipe on a thread, keeping only the last OUTPUT_TAIL_BYTES.

    An unread pipe blocks the child once it fills (about 64 KB on Linux).
    """

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self._tail = bytearray()
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        while chunk := self._stream.read1(65_536):
            self._tail += chunk
            del self._tail[:-OUTPUT_TAIL_BYTES]

    def finish(self) -> str:
        """Return the captured tail. Call only once the child is exiting or stopped."""
        self._thread.join(timeout=5)
        if not self._thread.is_alive():
            self._stream.close()
        return self._tail.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def stop_process(process: subprocess.Popen[bytes]) -> None:
    """End a child that is still running; does nothing once it has exited."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
