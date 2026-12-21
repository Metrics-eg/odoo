from datetime import timedelta

from odoo import api, models

from odoo.addons.cron_wake.tools import sender, settings

POSTCOMMIT_KEY = 'cron_wake.due'


def queue_due(env, due):
    """ Push ``due`` to the scheduler once the current transaction is
    committed. Only the earliest due time of a transaction is pushed, and
    nothing is pushed when the transaction is rolled back. """
    if not due or not settings.is_enabled():
        return
    cr = env.cr
    data = cr.postcommit.data
    current = data.get(POSTCOMMIT_KEY)
    if current is None:
        dbname = cr.dbname

        @cr.postcommit.add
        def cron_wake_push():
            if earliest := data.pop(POSTCOMMIT_KEY, None):
                sender.push(dbname, earliest)

    if current is None or due < current:
        data[POSTCOMMIT_KEY] = due


class IrCron(models.Model):
    _inherit = 'ir.cron'

    @staticmethod
    def _cron_wake_next_due(cr):
        """ Return the earliest time (naive UTC) at which a job becomes
        ready, according to the same rules as ``_get_ready_sql_condition``,
        or ``None`` when no job is active. """
        cr.execute("""
            SELECT LEAST(
                (SELECT min(nextcall) FROM ir_cron WHERE active),
                (SELECT min(t.call_at)
                   FROM ir_cron_trigger t
                   JOIN ir_cron c ON c.id = t.cron_id
                  WHERE c.active)
            )
        """)
        return cr.fetchone()[0]

    @api.model_create_multi
    def create(self, vals_list):
        crons = super().create(vals_list)
        if settings.is_enabled():
            queue_due(self.env, min(crons.filtered('active').mapped('nextcall'), default=None))
        return crons

    def write(self, vals):
        res = super().write(vals)
        if ('nextcall' in vals or vals.get('active')) and settings.is_enabled():
            active = self.filtered('active')
            dues = active.mapped('nextcall')
            if vals.get('active'):
                # triggers added while the job was inactive count now
                dues += self.env['ir.cron.trigger'].sudo().search([('cron_id', 'in', active.ids)]).mapped('call_at')
            queue_due(self.env, min(dues, default=None))
        return res

    @api.model
    def _reschedule_asap(self, job):
        # A partially done job inserts a trigger with raw SQL: push it. Not
        # "now": a job that processed nothing would be called back in a
        # loop. Cron threads come back at their next poll, up to a minute
        # later; the scheduler comes back after the same minimum delay.
        super()._reschedule_asap(job)
        now = self.env.cr.now().replace(microsecond=0, tzinfo=None)
        queue_due(self.env, now + timedelta(seconds=settings.get_float('cron_wake_min_delay')))

    def _register_hook(self):
        # on every registry load (startup, install, upgrade), re-arm the
        # scheduler from the database, which heals a push lost earlier
        super()._register_hook()
        if settings.is_enabled():
            queue_due(self.env, self._cron_wake_next_due(self.env.cr))


class IrCronTrigger(models.Model):
    _inherit = 'ir.cron.trigger'

    # ir.cron._trigger() creates its triggers here too
    @api.model_create_multi
    def create(self, vals_list):
        triggers = super().create(vals_list)
        if settings.is_enabled():
            triggers._cron_wake_queue()
        return triggers

    def write(self, vals):
        res = super().write(vals)
        if ('call_at' in vals or 'cron_id' in vals) and settings.is_enabled():
            self._cron_wake_queue()
        return res

    def _cron_wake_queue(self):
        # triggers of an inactive job do not make it run
        active = self.sudo().filtered(lambda trigger: trigger.cron_id.active)
        queue_due(self.env, min(active.mapped('call_at'), default=None))
