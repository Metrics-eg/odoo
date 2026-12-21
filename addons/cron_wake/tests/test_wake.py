import json
import time
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields, sql_db
from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger

from .common import ENABLED, SCHEDULER_URL, SECRET, cron_values, cron_wake_options
from odoo.addons.cron_wake.tools import sender, signing

URL = '/cron_wake/run'


@tagged('post_install', '-at_install')
class TestWake(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.cron'].search([]).active = False
        cls.now = fields.Datetime.now()
        cls.cron = cls.env['ir.cron'].create(cron_values(cls.env, nextcall=cls.now - timedelta(hours=1)))

    def setUp(self):
        super().setUp()
        self.enterContext(cron_wake_options(**ENABLED))
        self.startPatcher(patch.object(sender, 'push'))

        # _process_jobs() opens its cursor with sql_db.db_connect(), which
        # registry test mode does not cover: give it a test cursor too
        db_connect = sql_db.db_connect
        registry = self.registry
        dbname = self.env.cr.dbname

        class TestConnection:
            def cursor(self):
                return registry.cursor()

        def patched_db_connect(to, allow_uri=False, readonly=False):
            if to == dbname:
                return TestConnection()
            return db_connect(to, allow_uri=allow_uri, readonly=readonly)

        self.startPatcher(patch.object(sql_db, 'db_connect', patched_db_connect))

    def wake(self, payload=None, *, secret=SECRET, ts=None, body=None, purpose=signing.WAKE):
        if body is None:
            body = json.dumps(payload if payload is not None else {'db': self.env.cr.dbname}).encode()
        headers = {'Content-Type': 'application/json', **signing.headers(secret, purpose, body, ts=ts)}
        return self.url_open(URL, data=body, headers=headers)

    def assert_signed(self, response):
        self.assertTrue(signing.verify(
            SECRET,
            signing.ANSWER,
            response.headers.get(signing.TIMESTAMP_HEADER),
            response.content,
            response.headers.get(signing.SIGNATURE_HEADER),
            300,
        ), "the response must be signed")

    def test_no_secret(self):
        with cron_wake_options(cron_wake_url=SCHEDULER_URL):
            response = self.wake()
        self.assertEqual(response.status_code, 404)

    @mute_logger('odoo.addons.cron_wake.controllers.main')
    def test_bad_signature(self):
        self.assertEqual(self.wake(secret='wrong').status_code, 403)
        self.assertEqual(self.wake(ts=int(time.time()) - 3600).status_code, 403)
        # a captured push or answer is not a valid wake request
        self.assertEqual(self.wake(purpose=signing.PUSH).status_code, 403)
        self.assertEqual(self.wake(purpose=signing.ANSWER).status_code, 403)
        body = json.dumps({'db': self.env.cr.dbname}).encode()
        response = self.url_open(URL, data=body, headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status_code, 403)
        self.cron.invalidate_recordset()
        self.assertFalse(self.cron.lastcall, "no job may run")

    def test_wrong_db(self):
        self.assertEqual(self.wake({'db': 'other'}).status_code, 400)
        self.assertEqual(self.wake({}).status_code, 400)
        self.assertEqual(self.wake([]).status_code, 400)
        self.assertEqual(self.wake(body=b'not json').status_code, 400)
        self.cron.invalidate_recordset()
        self.assertFalse(self.cron.lastcall, "no job may run")

    def test_not_installed(self):
        # a server-wide module routes in every database, installed or not
        with patch.object(self.registry, '_init_modules', self.registry._init_modules - {'cron_wake'}):
            self.assertEqual(self.wake().status_code, 404)
        self.cron.invalidate_recordset()
        self.assertFalse(self.cron.lastcall, "no job may run")

    def test_body_too_large(self):
        response = self.wake(body=b'{"db": "' + b'x' * 70_000 + b'"}')
        self.assertEqual(response.status_code, 413)

    def test_get(self):
        response = self.url_open(URL)
        self.assertIn(response.status_code, (404, 405))

    def test_wake_runs_due_jobs(self):
        response = self.wake()
        response.raise_for_status()
        self.assert_signed(response)

        self.cron.invalidate_recordset()
        self.assertTrue(self.cron.lastcall, "the due job must have run")
        self.assertGreater(self.cron.nextcall, self.now)

        payload = response.json()
        self.assertEqual(payload['db'], self.env.cr.dbname)
        self.assertEqual(payload['next_due'], self.cron.nextcall.strftime('%Y-%m-%dT%H:%M:%SZ'))

    def test_next_due_floor(self):
        """ When the due jobs could not run, the next due time stays in the
        past: the answer must not make the scheduler call back at once. """
        with patch.object(self.registry['ir.cron'], '_process_jobs') as process_jobs:
            response = self.wake()
        response.raise_for_status()
        process_jobs.assert_called_once_with(self.env.cr.dbname)
        next_due = datetime.strptime(response.json()['next_due'], '%Y-%m-%dT%H:%M:%SZ')
        self.assertGreaterEqual(next_due, self.now + timedelta(seconds=60))

    def test_nothing_active(self):
        self.cron.active = False
        response = self.wake()
        response.raise_for_status()
        self.assert_signed(response)
        self.assertIsNone(response.json()['next_due'])
