import os

from odoo.tools import config

DEFAULTS = {
    'cron_wake_url': '',
    'cron_wake_secret': '',
    'cron_wake_tolerance': 300,
    'cron_wake_timeout': 5,
    'cron_wake_min_delay': 60,
    'db_idle_close': 0,
}


def get(name, default=None):
    """ Return the option ``name``, read from the environment variable
    ``ODOO_<NAME>`` first, then from the configuration file, then from
    ``default``.

    Odoo keeps options it does not know as raw strings and does not map
    them to environment variables, hence this helper.
    """
    if default is None:
        default = DEFAULTS.get(name)
    return os.getenv('ODOO_' + name.upper()) or config.get(name) or default


def get_int(name):
    """ Return the option ``name`` as an integer, or its default when the
    value cannot be parsed. """
    try:
        return int(get(name))
    except (TypeError, ValueError):
        return int(DEFAULTS[name])


def get_float(name):
    """ Return the option ``name`` as a float, or its default when the
    value cannot be parsed. """
    try:
        return float(get(name))
    except (TypeError, ValueError):
        return float(DEFAULTS[name])


def is_enabled():
    """ The push side is enabled when both the scheduler URL and the
    shared secret are configured: an unsigned push would be rejected. """
    return bool(get('cron_wake_url') and get('cron_wake_secret'))


def is_prefork_master():
    """ Whether this process is, or is about to become, the master of the
    prefork server. The master forks the workers, so it must not run
    threads: a child would inherit the locks they hold.

    Server-wide modules are loaded before the server object exists, so
    this is also true in other processes with ``workers`` in their
    configuration (``odoo-bin shell``, a WSGI server). """
    import odoo  # noqa: PLC0415
    if getattr(odoo, 'evented', False) or not config['workers']:
        return False
    from odoo.service import server  # noqa: PLC0415
    return server.server is None or server.server.pid == os.getpid()


def is_running_prefork_master():
    """ Whether this process is the master of a running prefork server:
    false while the server starts, and in any other process. """
    import odoo  # noqa: PLC0415
    if getattr(odoo, 'evented', False) or not config['workers']:
        return False
    from odoo.service import server  # noqa: PLC0415
    return isinstance(server.server, server.PreforkServer) and server.server.pid == os.getpid()
