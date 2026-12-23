from __future__ import annotations

import logging
import os
import time

import psutil


def kill_tree(pid: int, timeout: float = 5.0) -> bool:
    """End a process NOVA started, and everything that process started.
    Returns True only once all of it is confirmed gone.

    On Windows `pi` is a pi.CMD wrapper: ending just that process leaves the
    node.exe doing the real work, still holding a connection to the gate.

    Refuses anything that is not NOVA's own direct child, so a wrong or
    recycled process id can never reach a process that belongs to the system
    or to another program."""
    me = os.getpid()
    if pid <= 4 or pid == me:
        logging.error("Refusing to end process %s", pid)
        return False
    try:
        root = psutil.Process(pid)
        if root.ppid() != me:
            logging.error("Refusing to end process %s: NOVA did not start it", pid)
            return False
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False

    # Pause each process before looking for its children, and look again until
    # nothing new turns up, so none can start in between.
    tree: list[psutil.Process] = []
    found = [root]
    while found:
        for process in found:
            try:
                process.suspend()
            except (psutil.Error, OSError):
                pass
        tree += found
        try:
            found = [child for child in root.children(recursive=True) if child not in tree]
        except psutil.Error:
            break

    for process in tree:
        try:
            process.kill()
        except (psutil.Error, OSError):
            pass
    deadline = time.monotonic() + timeout
    while any(_alive(process) for process in tree):
        if time.monotonic() >= deadline:
            logging.error("Processes still running after being ended: %s", [p.pid for p in tree if _alive(p)])
            return False
        time.sleep(0.05)
    return True


def _alive(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:
        return True
