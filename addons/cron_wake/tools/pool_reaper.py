""" Close pooled database connections that stay idle too long.

Odoo only closes idle connections when it borrows one from the pool
(``ODOO_DB_MAX_IDLE_TIMEOUT``, see ``ConnectionPool.borrow``), so a server
without traffic keeps its connections open forever, and a serverless
PostgreSQL never suspends. This module runs the same clean-up from a
timer.

It relies on private attributes of :class:`odoo.sql_db.ConnectionPool`:
``_lock``, ``_free_connections`` and ``PsycoConnection._pool_last_used``.
The tests pin them.
"""
import logging
import os
import threading
import time

import odoo
from odoo import sql_db
from odoo.tools import reverse_enumerate

from . import settings

_logger = logging.getLogger(__name__)

_grace = 0.0
_thread = None
_master_pid = None


def reap(pool, grace, now=None):
    """ Close and remove the free connections of ``pool`` unused for more
    than ``grace`` seconds. Connections in use are never touched. Return the
    number of connections closed. """
    if now is None:
        now = time.time()
    close_used_before = now - grace
    count = 0
    with pool._lock:
        for i, cnx in reverse_enumerate(pool._free_connections):
            if not cnx.closed and cnx._pool_last_used < close_used_before:
                cnx.close()
                count += 1
            if cnx.closed:
                pool._free_connections.pop(i)
    return count


def reap_all(grace):
    count = 0
    for pool in (sql_db._Pool, sql_db._Pool_readonly):
        if pool is not None:
            count += reap(pool, grace)
    return count


def _loop(grace):
    interval = max(grace / 2, 1)
    while True:
        time.sleep(interval)
        try:
            count = reap_all(grace)
            if count:
                _logger.debug("cron_wake: closed %d idle database connection(s)", count)
        except Exception:
            _logger.exception("cron_wake: error while closing idle database connections")


def _spawn():
    global _thread  # noqa: PLW0603
    _thread = threading.Thread(target=_loop, args=(_grace,), name='odoo.cron_wake.pool_reaper', daemon=True)
    _thread.start()


def _after_fork_in_child():
    # only in the workers forked by the prefork master: a process forked
    # by a worker would share the worker's connections
    if os.getppid() == _master_pid:
        _spawn()


def start():
    """ Start closing idle connections in this process when
    ``db_idle_close`` is set. Return whether it is enabled.

    The prefork master runs no thread (it forks the workers, and a child
    would inherit the locks held by the thread): each worker it forks
    starts its own thread instead. The master's own connections are closed
    by the server after it loads the registries and before each fork.
    """
    global _grace, _master_pid  # noqa: PLW0603
    grace = settings.get_float('db_idle_close')
    if grace <= 0:
        return False
    if getattr(odoo, 'evented', False):
        # the gevent process serves long-polling and websockets only
        return False
    if _grace:
        return True  # already started
    _grace = grace
    if settings.is_prefork_master():
        _master_pid = os.getpid()
        os.register_at_fork(after_in_child=_after_fork_in_child)
    else:
        _spawn()
    _logger.info("cron_wake: closing database connections idle for more than %ss", grace)
    return True
