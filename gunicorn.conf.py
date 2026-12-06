"""Gunicorn settings for StoryZenic ERP (loaded with `gunicorn -c gunicorn.conf.py`)."""
import os
import re

from gunicorn.glogging import Logger

bind = os.environ.get("GUNICORN_BIND", "0.0.0.0:5000")
workers = int(os.environ.get("WEB_CONCURRENCY", "4"))
threads = int(os.environ.get("GUNICORN_THREADS", "4"))
timeout = 60
graceful_timeout = 30
max_requests = 1000
max_requests_jitter = 100
worker_tmp_dir = "/dev/shm"  # nosec B108  # noqa: S108 - RAM-backed heartbeat dir recommended by gunicorn
accesslog = "-"
errorlog = "-"
access_log_format = '%({x-forwarded-for}i)s "%(m)s %(U)s" %(s)s %(b)s %(L)s %({x-request-id}i)s'
_SAFE_XFF = re.compile(r"[^0-9A-Fa-f:., ]")
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")

_SECRET_PATH_PATTERNS = (
    (re.compile(r"(/calendar/feed/)[^/\s\"?]+"), r"\1<redacted>"),
    (re.compile(r"(/sign/)[^/\s\"?]+"), r"\1<redacted>"),
    (re.compile(r"(/crm/email/track/[^/\s\"?]+/)[^/\s\"?]+"), r"\1<redacted>"),
    (re.compile(r"(/crm/email/unsubscribe/)[^/\s\"?]+"), r"\1<redacted>"),
    (re.compile(r"(/api/v1/webhooks/email/unsubscribe/)[^/\s\"?]+"), r"\1<redacted>"),
)


def scrub_path(value: str) -> str:
    for pattern, repl in _SECRET_PATH_PATTERNS:
        value = pattern.sub(repl, value)
    return value


class ScrubbingLogger(Logger):
    """Access log without query strings and without bearer-style tokens embedded in URL paths."""

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        xff = atoms.get("{x-forwarded-for}i")
        if xff is not None and xff != "-":
            atoms["{x-forwarded-for}i"] = _SAFE_XFF.sub("", xff)[:128] or "-"
        rid = atoms.get("{x-request-id}i")
        if rid is not None and rid != "-" and not _VALID_REQUEST_ID.match(rid):
            atoms["{x-request-id}i"] = "invalid"
        if "U" in atoms:
            atoms["U"] = scrub_path(atoms["U"])
        if "q" in atoms:
            atoms["q"] = ""
        if "r" in atoms:
            atoms["r"] = scrub_path(atoms["r"].split("?", 1)[0])
        return atoms


logger_class = ScrubbingLogger
