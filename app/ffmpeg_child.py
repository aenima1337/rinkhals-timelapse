"""Exec FFmpeg with Linux parent-death cleanup, without using preexec_fn."""
import ctypes
import os
import signal
import sys


if __name__ == "__main__":
    parent = int(sys.argv[1])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Could not set FFmpeg parent-death signal")
    if os.getppid() != parent:
        sys.exit("Render worker exited before FFmpeg started")
    os.execvp(sys.argv[2], sys.argv[2:])
