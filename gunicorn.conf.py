# Loaded by gunicorn from the working directory (the repo root); the start command
# is unchanged. Masks the Messenger verify token in the access log (config/access_log.py).
import os

from config.access_log import MaskingLogger

logger_class = MaskingLogger

# More than one worker: with one, every sync view queued behind slow outbound calls.
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
timeout = 60
graceful_timeout = 30
