"""What a client is told when something breaks on the server.

An exception's text is for the operator, not the caller: it carries file
paths, host names, library internals and sometimes pieces of the data. Routes
used to return it as is (``{"error": str(e)}``, and one returned the whole
traceback). They now log it here and answer with a short reference that lets
the operator find the matching line in the log.
"""

from __future__ import annotations

import logging
import secrets

from flask import jsonify

logger = logging.getLogger("smartdatatest.errors")

GENERIC_MESSAGE = "Erro interno ao processar a requisição."


def log_exception(exc: BaseException, where: str) -> str:
    """Log *exc* with its traceback and return the reference given to the client."""
    reference = secrets.token_hex(4)
    logger.error("[%s] %s: %s", reference, where, exc, exc_info=exc)
    return reference


def internal_error(exc: BaseException, where: str, status: int = 500, **extra):
    """A JSON error response that reveals nothing about *exc*."""
    reference = log_exception(exc, where)
    return jsonify({"error": GENERIC_MESSAGE, "reference": reference, **extra}), status
