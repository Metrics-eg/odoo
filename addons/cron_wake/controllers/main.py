import json
import logging
import threading
import time
from datetime import timedelta

from odoo import fields, http
from odoo.http import request

from odoo.addons.cron_wake.tools import settings, signing

_logger = logging.getLogger(__name__)

# a wake request is a few dozen bytes: never read (and hash) more
MAX_BODY_SIZE = 64 * 1024


class CronWake(http.Controller):

    # readonly=False: auth='none' routes default to a read-only cursor, on
    # the replica when there is one, but the jobs write
    @http.route('/cron_wake/run', type='http', auth='none', methods=['POST'], csrf=False, save_session=False, readonly=False)
    def cron_wake_run(self):
        """ Run the jobs that are due on this database, then answer with the
        time the next job becomes due, so the scheduler can re-arm itself.

        The request and the answer are signed with ``cron_wake_secret``,
        see :mod:`odoo.addons.cron_wake.tools.signing`.
        """
        secret = settings.get('cron_wake_secret')
        if not secret:
            return request.make_response(b'', status=404)

        httprequest = request.httprequest
        if (httprequest.content_length or 0) > MAX_BODY_SIZE:
            return request.make_response(b'', status=413)
        httprequest.max_content_length = MAX_BODY_SIZE
        body = httprequest.get_data()
        if not signing.verify(
            secret,
            signing.WAKE,
            httprequest.headers.get(signing.TIMESTAMP_HEADER),
            body,
            httprequest.headers.get(signing.SIGNATURE_HEADER),
            settings.get_int('cron_wake_tolerance'),
        ):
            _logger.warning("cron_wake: rejected a wake request with an invalid signature or timestamp")
            return request.make_response(b'', status=403)

        try:
            db = json.loads(body)['db']
        except (ValueError, TypeError, KeyError):
            return request.make_response(b'', status=400)
        if not db or db != request.db:
            return request.make_response(b'', status=400)
        # as a server-wide module, the route exists in every database, but
        # the ir.cron extension only where the module is installed
        if 'cron_wake' not in request.env.registry._init_modules:
            return request.make_response(b'', status=404)

        # nothing was written: end the request's transaction rather than
        # leaving it idle in transaction while the jobs run
        request.env.cr.rollback()

        start = time.monotonic()
        # opens its own cursor and commits after each job, like a cron worker
        request.env.registry['ir.cron']._process_jobs(db)
        # _process_jobs() removes the attribute set for the logs of this request
        threading.current_thread().dbname = db

        # the request cursor's snapshot predates the jobs: use a fresh one
        with request.env.registry.cursor() as cr:
            next_due = request.env.registry['ir.cron']._cron_wake_next_due(cr)

        # Jobs that are still due could not run (locked by a concurrent
        # wake, database waiting for an upgrade...): do not let the
        # scheduler call back in a loop. This is the polling interval of
        # the cron threads.
        if next_due is not None:
            floor = fields.Datetime.now() + timedelta(seconds=settings.get_float('cron_wake_min_delay'))
            next_due = max(next_due, floor)

        _logger.info(
            "cron_wake: processed the due jobs of %s in %.2fs, next due at %s",
            db, time.monotonic() - start, next_due,
        )
        answer = json.dumps({
            'db': db,
            'next_due': next_due and next_due.strftime('%Y-%m-%dT%H:%M:%SZ'),
        }).encode()
        return request.make_response(answer, headers=[
            ('Content-Type', 'application/json'),
            *signing.headers(secret, signing.ANSWER, answer).items(),
        ])
