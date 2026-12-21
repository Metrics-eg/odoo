import os
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import odoo
from odoo import sql_db
from odoo.service import server as odoo_server
from odoo.tests import BaseCase, tagged
from odoo.tests.common import get_db_name
from odoo.tools import OrderedSet, config

from .common import ENABLED, cron_wake_options
from odoo.addons.cron_wake.tools import pool_reaper, sender, settings

NOW = 100_000.0


class FakeConnection:
    def __init__(self, last_used, closed=False):
        self._pool_last_used = last_used
        self.closed = closed

    def close(self):
        self.closed = True


@tagged('post_install', '-at_install')
class TestPoolReaper(BaseCase):

    def test_reap_fake_pool(self):
        stale = FakeConnection(NOW - 120)
        fresh = FakeConnection(NOW - 10)
        dead = FakeConnection(NOW - 5, closed=True)
        used = FakeConnection(NOW - 1000)
        pool = SimpleNamespace(
            _lock=threading.Lock(),
            _free_connections=[stale, fresh, dead],
            _used_connections=OrderedSet([used]),
        )
        self.assertEqual(pool_reaper.reap(pool, 60, now=NOW), 1)
        self.assertTrue(stale.closed)
        self.assertFalse(fresh.closed)
        self.assertFalse(used.closed, "a connection in use is never closed")
        self.assertEqual(pool._free_connections, [fresh])
        self.assertEqual(list(pool._used_connections), [used])
        self.assertFalse(pool._lock.locked())

    def test_reap_real_pool(self):
        """ Pins the private API of ConnectionPool the reaper relies on. """
        _db, connection_info = sql_db.connection_info_for(get_db_name())
        pool = sql_db.ConnectionPool(maxconn=2)
        self.addCleanup(pool.close_all)
        cnx = pool.borrow(connection_info)
        in_use = pool.borrow(connection_info)
        pool.give_back(cnx)
        self.assertEqual(pool._free_connections, [cnx])
        self.assertIn(in_use, pool._used_connections)

        self.assertEqual(pool_reaper.reap(pool, 60), 0, "a recently used connection is kept")
        cnx._pool_last_used -= 120
        self.assertEqual(pool_reaper.reap(pool, 60), 1)
        self.assertTrue(cnx.closed)
        self.assertFalse(in_use.closed)
        self.assertEqual(pool._free_connections, [])
        pool.give_back(in_use)

    def test_module_pools(self):
        self.assertTrue(hasattr(sql_db, '_Pool'))
        self.assertTrue(hasattr(sql_db, '_Pool_readonly'))
        with (
            patch.object(sql_db, '_Pool', None),
            patch.object(sql_db, '_Pool_readonly', None),
        ):
            self.assertEqual(pool_reaper.reap_all(60), 0)

    def test_start(self):
        self.patch(pool_reaper, '_grace', 0.0)
        self.patch(pool_reaper, '_master_pid', None)
        spawn = self.startPatcher(patch.object(pool_reaper, '_spawn'))
        register_at_fork = self.startPatcher(patch.object(pool_reaper.os, 'register_at_fork'))

        with cron_wake_options():
            self.assertFalse(pool_reaper.start(), "off by default")
        with cron_wake_options(db_idle_close='0'):
            self.assertFalse(pool_reaper.start())
        with cron_wake_options(db_idle_close='60'), patch.object(odoo, 'evented', True, create=True):
            self.assertFalse(pool_reaper.start(), "never in the gevent process")
        spawn.assert_not_called()
        register_at_fork.assert_not_called()

        # threaded server: a thread in this process
        with cron_wake_options(db_idle_close='60'), patch.object(settings, 'is_prefork_master', return_value=False):
            self.assertTrue(pool_reaper.start())
            self.assertTrue(pool_reaper.start(), "starting twice is a no-op")
        spawn.assert_called_once()
        register_at_fork.assert_not_called()
        self.assertEqual(pool_reaper._grace, 60)

    def test_start_prefork_master(self):
        """ The master runs no thread: each forked worker starts one. """
        self.patch(pool_reaper, '_grace', 0.0)
        self.patch(pool_reaper, '_master_pid', None)
        spawn = self.startPatcher(patch.object(pool_reaper, '_spawn'))
        register_at_fork = self.startPatcher(patch.object(pool_reaper.os, 'register_at_fork'))
        with cron_wake_options(db_idle_close='60'), patch.object(settings, 'is_prefork_master', return_value=True):
            self.assertTrue(pool_reaper.start())
        spawn.assert_not_called()
        register_at_fork.assert_called_once_with(after_in_child=pool_reaper._after_fork_in_child)
        self.assertEqual(pool_reaper._master_pid, os.getpid())

    def test_after_fork_in_child(self):
        spawn = self.startPatcher(patch.object(pool_reaper, '_spawn'))
        # a worker forked by the master
        self.patch(pool_reaper, '_master_pid', os.getppid())
        pool_reaper._after_fork_in_child()
        spawn.assert_called_once()
        # a process forked by a worker shares the worker's connections
        spawn.reset_mock()
        self.patch(pool_reaper, '_master_pid', os.getppid() + 1)
        pool_reaper._after_fork_in_child()
        spawn.assert_not_called()


@tagged('post_install', '-at_install')
class TestPreforkMaster(BaseCase):

    def test_is_prefork_master(self):
        master = SimpleNamespace(pid=os.getpid())
        worker = SimpleNamespace(pid=os.getpid() + 1)  # the master's pid, seen from a worker
        cases = [
            (0, None, False),       # threaded server
            (2, None, True),        # server-wide modules load before the server exists
            (2, master, True),
            (2, worker, False),
        ]
        for workers, server, expected in cases:
            with (
                self.subTest(workers=workers, server=server),
                patch.dict(config.options, {'workers': workers}),
                patch.object(odoo_server, 'server', server),
            ):
                self.assertEqual(settings.is_prefork_master(), expected)
        with (
            patch.dict(config.options, {'workers': 2}),
            patch.object(odoo_server, 'server', None),
            patch.object(odoo, 'evented', True, create=True),
        ):
            self.assertFalse(settings.is_prefork_master(), "the gevent process is not the master")

    def test_is_running_prefork_master(self):
        master = object.__new__(odoo_server.PreforkServer)
        master.pid = os.getpid()
        worker = object.__new__(odoo_server.PreforkServer)
        worker.pid = os.getpid() + 1
        threaded = SimpleNamespace(pid=os.getpid())
        cases = [
            (0, master, False),
            (2, None, False),       # starting, or a shell or WSGI process
            (2, master, True),
            (2, worker, False),
            (2, threaded, False),
        ]
        for workers, server, expected in cases:
            with (
                self.subTest(workers=workers, server=server),
                patch.dict(config.options, {'workers': workers}),
                patch.object(odoo_server, 'server', server),
            ):
                self.assertEqual(settings.is_running_prefork_master(), expected)

    def _keep_sender_state(self):
        # _after_fork_in_child() replaces the sender's lock and thread
        for name in ('_lock', '_cond', '_thread', '_thread_pid', '_master_pid'):
            self.patch(sender, name, getattr(sender, name))
        self.addCleanup(sender._pending.clear)

    def test_master_hands_pushes_to_next_worker(self):
        self._keep_sender_state()
        ensure_thread = self.startPatcher(patch.object(sender, '_ensure_thread'))
        post = self.startPatcher(patch.object(sender, '_post'))
        register_at_fork = self.startPatcher(patch.object(os, 'register_at_fork'))
        self.patch(sender, '_fork_hook_registered', False)
        self.patch(sender, '_master_pid', None)
        early, late = datetime(2030, 1, 1), datetime(2030, 1, 2)
        with (
            cron_wake_options(**ENABLED),
            patch.object(settings, 'is_running_prefork_master', return_value=True),
        ):
            sender.push('db1', late)
            sender.push('db1', early)
        # the master neither sends nor starts a thread
        post.assert_not_called()
        ensure_thread.assert_not_called()
        register_at_fork.assert_called_once()
        self.assertEqual(sender._master_pid, os.getpid())
        self.assertEqual(sender._pending, {'db1': early.replace(tzinfo=UTC)})

        # the worker forked next sends it: here, this process stands for the
        # worker and its parent for the master
        self.patch(sender, '_master_pid', os.getppid())
        with cron_wake_options(**ENABLED):
            sender._after_fork_in_child()
        ensure_thread.assert_called_once()
        self.assertEqual(sender._pending, {'db1': early.replace(tzinfo=UTC)})
        self.assertIsNone(sender._master_pid)

        # the master forgets it once the worker is forked
        sender._pending['db1'] = early.replace(tzinfo=UTC)
        self.patch(sender, '_master_pid', os.getpid())
        sender._after_fork_in_parent()
        self.assertEqual(sender._pending, {})

    def test_other_fork_sends_nothing(self):
        # a child of anything but the master leaves the pushes to its parent
        self._keep_sender_state()
        ensure_thread = self.startPatcher(patch.object(sender, '_ensure_thread'))
        sender._pending['db1'] = datetime(2030, 1, 1, tzinfo=UTC)
        self.patch(sender, '_master_pid', None)
        sender._after_fork_in_child()
        ensure_thread.assert_not_called()
        self.assertEqual(sender._pending, {})
        self.patch(sender, '_master_pid', os.getpid())
        sender._after_fork_in_parent()
        sender._pending['db1'] = datetime(2030, 1, 1, tzinfo=UTC)
        self.patch(sender, '_master_pid', os.getppid() + 1)
        sender._after_fork_in_child()
        ensure_thread.assert_not_called()
        self.assertEqual(sender._pending, {})
