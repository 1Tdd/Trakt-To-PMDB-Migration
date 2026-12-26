"""Cooperative cancellation, waiting and lifetime limits, isolated per worker thread."""
import math
import threading
import time

MAX_JOB_SECONDS = 6 * 60 * 60
LONG_WAIT_SECONDS = 60
# Set while the server stops: jobs may finish, but a long wait must not hold up a restart.
shutdown_requested = threading.Event()
_worker = threading.local()


class MigrationStopped(Exception):
    pass


class JobControl:
    def __init__(self, max_seconds=MAX_JOB_SECONDS):
        self.cancelled = threading.Event()
        self.deadline = time.monotonic() + max_seconds
        self.waiting = False  # True during a long wait, when the job leaves its place to others.

    def check(self):
        if self.cancelled.is_set():
            raise MigrationStopped("Migration stopped by the user.")
        if time.monotonic() >= self.deadline:
            raise MigrationStopped("Migration stopped after reaching its 6-hour time limit.")


def bind(control):
    _worker.control = control


def checkpoint():
    control = getattr(_worker, "control", None)
    if control:
        control.check()


def seconds_left():
    """Remaining lifetime of the current job; unlimited outside the web server."""
    control = getattr(_worker, "control", None)
    return control.deadline - time.monotonic() if control else math.inf


def pause(seconds):
    """Wait inside a job without outliving its cancellation, its deadline or a server stop."""
    control = getattr(_worker, "control", None)
    if control is None:
        time.sleep(seconds)
        return
    end = time.monotonic() + seconds
    control.waiting = seconds > LONG_WAIT_SECONDS
    try:
        while (remaining := end - time.monotonic()) > 0:
            if remaining > LONG_WAIT_SECONDS and shutdown_requested.is_set():
                raise MigrationStopped("Migration stopped because the server is restarting.")
            control.cancelled.wait(min(remaining, 1))
            control.check()
    finally:
        control.waiting = False
