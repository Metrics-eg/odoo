import logging

from . import controllers, models, tools
from .tools import pool_reaper, settings

_logger = logging.getLogger(__name__)


def post_load():
    url, secret = settings.get('cron_wake_url'), settings.get('cron_wake_secret')
    if url and not secret:
        _logger.warning("cron_wake: cron_wake_url is set but cron_wake_secret is not, the next due times are not pushed")
    elif secret and not url:
        _logger.warning("cron_wake: cron_wake_secret is set but cron_wake_url is not, the next due times are not pushed")
    pool_reaper.start()
