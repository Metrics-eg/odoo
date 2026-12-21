{
    'name': 'Cron Wake',
    'summary': 'Run scheduled actions on demand from an external scheduler',
    'description': """
Lets a deployment on a serverless PostgreSQL (scale to zero) turn off the
cron polling and the idle database connections. Odoo pushes the next due
time of its scheduled actions to an external scheduler, which calls a
signed endpoint back to run the due jobs. See README.md.
""",
    'category': 'Hidden/Tools',
    'version': '1.0',
    'post_load': 'post_load',
    'author': 'Metrics',
    'license': 'LGPL-3',
}
