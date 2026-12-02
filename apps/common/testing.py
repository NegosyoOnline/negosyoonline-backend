"""Test helpers shared across apps."""
from django.test import override_settings


def eager_tasks(cls):
    """Class decorator: run Celery tasks inline for every test in the class, whatever REDIS_URL is.

    Settings turn Celery eager only when REDIS_URL is unset, and Celery copies its settings once, so
    `override_settings` alone is not reliable once another test has already used the app. This sets the setting and
    the live Celery app config, and puts both back after each test."""
    from config.celery import app

    cls = override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)(cls)
    original = cls.setUp

    def setUp(self):
        for key in ("task_always_eager", "task_eager_propagates"):
            previous = app.conf.get(key, False)
            app.conf[key] = True
            self.addCleanup(app.conf.__setitem__, key, previous)
        original(self)

    cls.setUp = setUp
    return cls
