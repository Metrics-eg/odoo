import os
import secrets
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tools import config

SCHEDULER_URL = 'https://scheduler.example.com/schedule'
SECRET = 'test-secret'
ENABLED = {'cron_wake_url': SCHEDULER_URL, 'cron_wake_secret': SECRET}


def cron_wake_options(**options):
    """ Return a context manager that sets the module's options to exactly
    ``options``, ignoring the ``ODOO_*`` environment overrides. """
    stack = ExitStack()
    stack.enter_context(patch.dict(os.environ, {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(('ODOO_CRON_WAKE_', 'ODOO_DB_IDLE_CLOSE'))
    }, clear=True))
    stack.enter_context(patch.dict(config.options, {
        'cron_wake_url': '',
        'cron_wake_secret': '',
        **options,
    }))
    return stack


def cron_values(env, **values):
    return {
        'name': f'cron_wake test {secrets.token_urlsafe(8)}',
        'state': 'code',
        'code': '',
        'model_id': env.ref('base.model_res_partner').id,
        'user_id': env.uid,
        'active': True,
        'interval_number': 1,
        'interval_type': 'days',
        'nextcall': fields.Datetime.now() + timedelta(hours=1),
        **values,
    }
