"""Test helpers shared across apps."""
from django.test import override_settings


def eager_tasks(cls):
    """Class decorator: run Celery tasks inline for every test in the class, whatever REDIS_URL is.

    Settings turn Celery eager only when REDIS_URL is unset, and Celery copies its settings the first time its config
    is read, so `override_settings` alone is not reliable once another test has already used the app. This sets the
    setting and the live Celery config, and puts both back after each test. The config is read first, before the
    override, so what is put back is the real value."""
    from config.celery import app

    original = cls.setUp

    def setUp(self):
        previous = {key: app.conf.get(key, False) for key in ("task_always_eager", "task_eager_propagates")}
        for key in previous:
            app.conf[key] = True
            self.addCleanup(app.conf.__setitem__, key, previous[key])
        override = override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
        override.enable()
        self.addCleanup(override.disable)
        original(self)

    cls.setUp = setUp
    return cls
