""" Process-wide sender of "next due time" pushes to the scheduler.

``push()`` only records the earliest due time per database and wakes a
background thread, so nothing slow runs in the request thread. The
thread posts the due times one database at a time, with a few retries.
The scheduler keeps the earliest due time it receives, so pushing a time
that is later than one already pushed is harmless.

The prefork master must not run threads: it keeps its pushes for the
next worker it forks, which sends them.
"""
import json
import logging
import os
import threading
import time
from datetime import UTC

import requests

from . import settings, signing

_logger = logging.getLogger(__name__)

# delays in seconds between the attempts of one push: 1 attempt + 3 retries
RETRY_DELAYS = (1, 4, 16)

_lock = threading.Lock()
_cond = threading.Condition(_lock)
_pending = {}       # {db_name: earliest due datetime (aware, UTC)}
_thread = None
_thread_pid = None
_fork_hook_registered = False
_master_pid = None  # set in the prefork master when it keeps pushes for its next worker


def _as_utc(dt):
    """ Odoo stores naive UTC datetimes; return an aware UTC datetime. """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def push(db, due):
    """ Schedule a push of ``due`` for ``db`` (non-blocking). """
    global _master_pid  # noqa: PLW0603
    if not due or not settings.is_enabled():
        return
    due = _as_utc(due)
    if settings.is_running_prefork_master():
        # The master forks the workers: it must not run threads, nor block
        # its loop on the network. It loads registries right before it
        # forks workers, so the next worker it forks sends the push.
        with _cond:
            _record(db, due)
            _ensure_fork_hooks()
            _master_pid = os.getpid()
        return
    with _cond:
        _record(db, due)
        _ensure_thread()
        _cond.notify()


def _record(db, due):
    """ Keep the earliest due time of ``db`` (lock held). """
    current = _pending.get(db)
    if current is None or due < current:
        _pending[db] = due


def _ensure_fork_hooks():
    global _fork_hook_registered  # noqa: PLW0603
    if not _fork_hook_registered:
        os.register_at_fork(after_in_parent=_after_fork_in_parent, after_in_child=_after_fork_in_child)
        _fork_hook_registered = True


def _ensure_thread():
    """ Start the sender thread of this process if needed (lock held).
    The thread is keyed by pid: a forked worker starts its own. """
    global _thread, _thread_pid  # noqa: PLW0603
    pid = os.getpid()
    if _thread is not None and _thread_pid == pid and _thread.is_alive():
        return
    _ensure_fork_hooks()
    _thread_pid = pid
    _thread = threading.Thread(target=_run, name='odoo.cron_wake.sender', daemon=True)
    _thread.start()


def _after_fork_in_parent():
    """ In the prefork master, the worker just forked sends the pending
    pushes: forget them. """
    if _master_pid == os.getpid():
        _pending.clear()


def _after_fork_in_child():
    """ A child must not inherit a lock held by a thread that does not
    exist in it. It sends the pushes the prefork master kept for it, and
    no other: any other parent sends its own. """
    global _lock, _cond, _thread, _thread_pid, _master_pid  # noqa: PLW0603
    inherited = dict(_pending) if _master_pid is not None and os.getppid() == _master_pid else {}
    _lock = threading.Lock()
    _cond = threading.Condition(_lock)
    _pending.clear()
    _thread = None
    _thread_pid = None
    _master_pid = None
    if inherited:
        with _cond:
            _pending.update(inherited)
            _ensure_thread()
            _cond.notify()


def _run():
    while True:
        with _cond:
            while not _pending:
                _cond.wait()
            db, due = _pending.popitem()
        try:
            _send(db, due)
        except Exception:
            _logger.exception("cron_wake: unexpected error while pushing the next due time of %s", db)


def _take_pending(db):
    with _cond:
        return _pending.pop(db, None)


def _send(db, due):
    """ Post ``due`` for ``db``, retrying on failure. Return whether the
    scheduler accepted it. """
    for delay in (*RETRY_DELAYS, None):
        # coalesce with a push recorded while the previous attempt ran
        newer = _take_pending(db)
        if newer is not None and newer < due:
            due = newer
        url = settings.get('cron_wake_url')
        secret = settings.get('cron_wake_secret')
        if not (url and secret):
            return False
        body = json.dumps({'db': db, 'due': _isoformat(due)}).encode()
        try:
            _post(url, body, {
                'Content-Type': 'application/json',
                **signing.headers(secret, signing.PUSH, body),
            })
        except Exception as e:  # noqa: BLE001
            if delay is None:
                _logger.warning("cron_wake: could not push the next due time %s of %s to the scheduler, giving up: %s", due, db, e)
                return False
            _logger.info("cron_wake: push of %s failed (%s), retrying in %ss", db, e, delay)
            _sleep(delay)
        else:
            _logger.debug("cron_wake: pushed next due time %s of %s", due, db)
            return True
    return False


def _isoformat(dt):
    return _as_utc(dt).strftime('%Y-%m-%dT%H:%M:%SZ')


def _post(url, body, headers):
    """ Single network seam, patched by the tests. """
    response = requests.post(url, data=body, headers=headers, timeout=settings.get_float('cron_wake_timeout'))
    response.raise_for_status()


def _sleep(seconds):
    time.sleep(seconds)
