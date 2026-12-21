import json
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import call, patch

from odoo import fields
from odoo.tests import BaseCase, TransactionCase, tagged

from .common import ENABLED, SCHEDULER_URL, SECRET, cron_values, cron_wake_options
from odoo.addons.cron_wake.tools import pool_reaper, sender, signing


@tagged('post_install', '-at_install')
class TestPush(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.now = fields.Datetime.now()
        cls.cron = cls.env['ir.cron'].create(cron_values(cls.env, nextcall=cls.now + timedelta(hours=5)))
        cls.cron_inactive = cls.env['ir.cron'].create(cron_values(cls.env, active=False))

    def setUp(self):
        super().setUp()
        self.enterContext(cron_wake_options(**ENABLED))
        self.push = self.startPatcher(patch.object(sender, 'push'))

    @contextmanager
    def committed(self):
        """ Yield an environment on a test cursor that is committed at the
        end, which runs the postcommit hooks. """
        with self.registry_test_mode(), self.registry.cursor() as cr:
            yield self.env(cr=cr)

    def test_create(self):
        due = self.now + timedelta(hours=3)
        with self.committed() as env:
            env['ir.cron'].create([
                cron_values(env, nextcall=due + timedelta(hours=1)),
                cron_values(env, nextcall=due),
                cron_values(env, nextcall=due - timedelta(hours=2), active=False),
            ])
        self.push.assert_called_once_with(self.env.cr.dbname, due)

    def test_create_inactive(self):
        with self.committed() as env:
            env['ir.cron'].create(cron_values(env, active=False))
        self.push.assert_not_called()

    def test_write_nextcall(self):
        due = self.now + timedelta(minutes=2)
        with self.committed() as env:
            env['ir.cron'].browse(self.cron.id).nextcall = due
        self.push.assert_called_once_with(self.env.cr.dbname, due)

    def test_write_other_field(self):
        with self.committed() as env:
            env['ir.cron'].browse(self.cron.id).priority = 3
        self.push.assert_not_called()

    def test_activate(self):
        with self.committed() as env:
            env['ir.cron'].browse(self.cron_inactive.id).active = True
        self.push.assert_called_once_with(self.env.cr.dbname, self.cron_inactive.nextcall)

    def test_deactivate(self):
        with self.committed() as env:
            env['ir.cron'].browse(self.cron.id).active = False
        self.push.assert_not_called()

    def test_trigger(self):
        at = self.now + timedelta(minutes=10)
        with self.committed() as env:
            env['ir.cron'].browse(self.cron.id)._trigger(at=[at + timedelta(minutes=5), at])
        self.push.assert_called_once_with(self.env.cr.dbname, at)

    def test_trigger_inactive(self):
        with self.committed() as env:
            env['ir.cron'].browse(self.cron_inactive.id)._trigger(at=self.now + timedelta(minutes=10))
        self.push.assert_not_called()

    def test_trigger_created_directly(self):
        """ Triggers added in the user interface, by RPC or by an import do
        not go through _trigger(). """
        at = self.now + timedelta(minutes=5)
        with self.committed() as env:
            env['ir.cron.trigger'].create([
                {'cron_id': self.cron.id, 'call_at': at + timedelta(minutes=1)},
                {'cron_id': self.cron.id, 'call_at': at},
                {'cron_id': self.cron_inactive.id, 'call_at': at - timedelta(minutes=1)},
            ])
        self.push.assert_called_once_with(self.env.cr.dbname, at)

    def test_trigger_moved(self):
        trigger = self.env['ir.cron.trigger'].create({'cron_id': self.cron.id, 'call_at': self.now + timedelta(hours=2)})
        at = self.now + timedelta(minutes=5)
        with self.committed() as env:
            env['ir.cron.trigger'].browse(trigger.id).call_at = at
        self.push.assert_called_once_with(self.env.cr.dbname, at)

    def test_activate_with_trigger(self):
        """ A trigger added while the job was inactive is due as soon as the
        job is activated, even when it is earlier than the job's nextcall. """
        at = self.now + timedelta(minutes=10)
        self.assertGreater(self.cron_inactive.nextcall, at)
        self.cron_inactive._trigger(at=at)
        with self.committed() as env:
            env['ir.cron'].browse(self.cron_inactive.id).active = True
        self.push.assert_called_once_with(self.env.cr.dbname, at)

    def test_reschedule_asap(self):
        # a partially done job comes back after the minimum delay, like a
        # cron thread at its next poll, so a job that processes nothing
        # does not make the scheduler call back in a loop
        with self.committed() as env:
            env['ir.cron']._reschedule_asap({'id': self.cron.id})
            now = env.cr.now().replace(microsecond=0)
        self.push.assert_called_once_with(self.env.cr.dbname, now + timedelta(seconds=60))

    def test_one_push_per_transaction(self):
        early = self.now + timedelta(minutes=1)
        with self.committed() as env:
            env['ir.cron'].browse(self.cron.id).nextcall = self.now + timedelta(minutes=30)
            env['ir.cron'].browse(self.cron.id)._trigger(at=early)
            env['ir.cron'].create(cron_values(env, nextcall=self.now + timedelta(minutes=20)))
        self.push.assert_called_once_with(self.env.cr.dbname, early)

    def test_one_push_per_commit(self):
        first = self.now + timedelta(minutes=1)
        second = self.now + timedelta(minutes=2)
        with self.committed() as env:
            env['ir.cron'].browse(self.cron.id).nextcall = first
            env.cr.commit()
            env['ir.cron'].browse(self.cron.id).nextcall = second
        self.assertEqual(self.push.call_args_list, [
            call(self.env.cr.dbname, first),
            call(self.env.cr.dbname, second),
        ])

    def test_rollback(self):
        with self.committed() as env:
            env['ir.cron'].browse(self.cron.id).nextcall = self.now + timedelta(minutes=1)
            env.cr.rollback()
        self.push.assert_not_called()

    def test_register_hook(self):
        with self.committed() as env:
            env['ir.cron'].search([('id', '!=', self.cron.id)]).active = False
            env['ir.cron'].browse(self.cron.id).nextcall = self.now + timedelta(hours=2)
            env['ir.cron'].browse(self.cron.id)._trigger(at=self.now + timedelta(hours=1))
            env.cr.commit()
            self.push.reset_mock()
            env['ir.cron']._register_hook()
        self.push.assert_called_once_with(self.env.cr.dbname, self.now + timedelta(hours=1))

    def test_next_due(self):
        IrCron = self.env['ir.cron']
        IrCron.search([]).active = False
        self.env.flush_all()
        self.assertIsNone(IrCron._cron_wake_next_due(self.env.cr))

        self.cron.active = True
        self.env.flush_all()
        self.assertEqual(IrCron._cron_wake_next_due(self.env.cr), self.cron.nextcall)

        at = self.cron.nextcall - timedelta(minutes=30)
        self.cron._trigger(at=at)
        self.env.flush_all()
        self.assertEqual(IrCron._cron_wake_next_due(self.env.cr), at)

        # triggers of an inactive job are ignored
        self.cron_inactive._trigger(at=at - timedelta(minutes=10))
        self.env.flush_all()
        self.assertEqual(IrCron._cron_wake_next_due(self.env.cr), at)

    def test_disabled(self):
        for options in ({}, {'cron_wake_url': SCHEDULER_URL}, {'cron_wake_secret': SECRET}):
            with self.subTest(options=options), cron_wake_options(**options):
                with self.committed() as env:
                    env['ir.cron'].browse(self.cron.id).nextcall = self.now + timedelta(minutes=1)
                    env['ir.cron'].create(cron_values(env))
                    env['ir.cron'].browse(self.cron.id)._trigger(at=self.now + timedelta(minutes=5))
                    env['ir.cron']._register_hook()
                self.push.assert_not_called()


# the real one, before the tests patch it
REAL_ENSURE_THREAD = sender._ensure_thread


@tagged('post_install', '-at_install')
class TestSender(BaseCase):

    def setUp(self):
        super().setUp()
        self.enterContext(cron_wake_options(**ENABLED))
        # never start the real thread
        self.startPatcher(patch.object(sender, '_ensure_thread'))
        self.post = self.startPatcher(patch.object(sender, '_post'))
        self.sleep = self.startPatcher(patch.object(sender, '_sleep'))
        self.addCleanup(sender._pending.clear)
        sender._pending.clear()

    def test_coalesce_to_minimum(self):
        due = datetime(2030, 1, 1, 12, 0)
        sender.push('db1', due + timedelta(minutes=5))
        sender.push('db1', due)
        sender.push('db1', due + timedelta(minutes=10))
        sender.push('db2', due + timedelta(hours=1))
        self.assertEqual(sender._pending, {
            'db1': due.replace(tzinfo=UTC),
            'db2': (due + timedelta(hours=1)).replace(tzinfo=UTC),
        })

    def test_disabled(self):
        with cron_wake_options():
            sender.push('db1', datetime(2030, 1, 1))
        self.assertEqual(sender._pending, {})
        sender._ensure_thread.assert_not_called()

    def test_thread_sends(self):
        # the real thread, on a lock of its own, so that once the test is
        # over it waits forever on a condition nobody else uses
        self.patch(sender, '_lock', threading.Lock())
        self.patch(sender, '_cond', threading.Condition(sender._lock))
        self.patch(sender, '_thread', None)
        self.patch(sender, '_thread_pid', None)
        self.patch(sender, '_fork_hook_registered', True)  # no real at-fork hook
        sent = threading.Event()
        self.post.side_effect = lambda *args: sent.set()
        due = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
        with sender._cond:
            sender._pending['db1'] = due
            REAL_ENSURE_THREAD()
            sender._cond.notify()
        self.assertTrue(sent.wait(5), "the thread must send the pending push")
        self.assertEqual(sender._thread.name, 'odoo.cron_wake.sender')
        self.assertEqual(json.loads(self.post.call_args.args[1]), {'db': 'db1', 'due': '2030-01-01T12:00:00Z'})
        self.assertEqual(sender._pending, {})

    def test_send(self):
        due = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
        self.assertTrue(sender._send('db1', due))
        self.post.assert_called_once()
        url, body, headers = self.post.call_args.args
        self.assertEqual(url, SCHEDULER_URL)
        self.assertEqual(json.loads(body), {'db': 'db1', 'due': '2030-01-01T12:00:00Z'})
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertTrue(signing.verify(
            SECRET, signing.PUSH, headers[signing.TIMESTAMP_HEADER], body, headers[signing.SIGNATURE_HEADER], 300,
        ))

    def test_retry_then_give_up(self):
        self.post.side_effect = OSError('connection refused')
        with self.assertLogs('odoo.addons.cron_wake.tools.sender', 'WARNING') as logs:
            self.assertFalse(sender._send('db1', datetime(2030, 1, 1, tzinfo=UTC)))
        self.assertEqual(self.post.call_count, 1 + len(sender.RETRY_DELAYS))
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], list(sender.RETRY_DELAYS))
        self.assertIn('giving up', logs.output[-1])

    def test_retry_then_succeed_with_earlier_due(self):
        due = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
        earlier = due - timedelta(hours=1)

        def fail_once(url, body, headers):
            if self.post.call_count == 1:
                # a push recorded while the first attempt runs
                sender._pending['db1'] = earlier
                error = 'timeout'
                raise OSError(error)

        self.post.side_effect = fail_once
        self.assertTrue(sender._send('db1', due))
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(json.loads(self.post.call_args.args[1])['due'], '2030-01-01T11:00:00Z')
        self.assertEqual(sender._pending, {})


@tagged('post_install', '-at_install')
class TestOffByDefault(BaseCase):

    def test_no_thread_no_call(self):
        threads_before = {t.name for t in threading.enumerate()}
        with (
            cron_wake_options(),
            patch.object(sender, '_post') as post,
            patch.object(pool_reaper.os, 'register_at_fork') as register_at_fork,
        ):
            sender.push('db1', datetime(2030, 1, 1))
            self.assertFalse(pool_reaper.start())
            from odoo.addons import cron_wake  # noqa: PLC0415
            cron_wake.post_load()
        post.assert_not_called()
        register_at_fork.assert_not_called()
        self.assertEqual(sender._pending, {})
        new_threads = {t.name for t in threading.enumerate()} - threads_before
        self.assertFalse({name for name in new_threads if name.startswith('odoo.cron_wake')})
