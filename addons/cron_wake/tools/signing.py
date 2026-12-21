""" HMAC-SHA256 signatures shared by Odoo and the external scheduler.

The signed message is ``<purpose>.<timestamp>.<body>``:

- the purpose binds a signature to one kind of message, so that a
  captured message of one kind is never accepted as another: ``push``
  (Odoo to the scheduler), ``wake`` (the scheduler to Odoo) and
  ``answer`` (Odoo's answer to a wake);
- the timestamp is a UNIX time in seconds, sent in
  ``X-Cron-Wake-Timestamp``; a receiver rejects a message outside its
  tolerance window.

The signature is the lowercase hex digest, sent in
``X-Cron-Wake-Signature``.
"""
import hashlib
import hmac
import time

from odoo.tools import consteq

TIMESTAMP_HEADER = 'X-Cron-Wake-Timestamp'
SIGNATURE_HEADER = 'X-Cron-Wake-Signature'

PUSH = 'push'
WAKE = 'wake'
ANSWER = 'answer'


def sign(secret, purpose, ts, body):
    """ Return the hex HMAC-SHA256 of ``body`` (bytes) for ``purpose`` at
    time ``ts``. """
    message = f'{purpose}.{ts}.'.encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify(secret, purpose, ts, body, sig, tolerance, now=None):
    """ Return whether ``sig`` is a valid signature of ``body`` for
    ``purpose`` at time ``ts``, and ``ts`` is within ``tolerance`` seconds
    of ``now``. """
    if not secret or not sig or not ts:
        return False
    ts = str(ts)
    if not (ts.isascii() and ts.isdigit()):
        return False
    if now is None:
        now = time.time()
    if abs(now - int(ts)) > tolerance:
        return False
    expected = sign(secret, purpose, ts, body)
    try:
        return consteq(expected.encode(), str(sig).encode())
    except UnicodeEncodeError:
        return False


def headers(secret, purpose, body, ts=None):
    """ Return the signature headers of ``body`` for ``purpose``. """
    if ts is None:
        ts = int(time.time())
    return {
        TIMESTAMP_HEADER: str(ts),
        SIGNATURE_HEADER: sign(secret, purpose, ts, body),
    }
