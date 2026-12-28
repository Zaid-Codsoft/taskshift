from celery.schedules import crontab

SECRET_KEY = "test"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django_celery_beat",
    "orders",
]
CELERY_BROKER_URL = "redis://localhost:6379/0"
CELERY_BEAT_SCHEDULE = {
    "nightly-report": {"task": "orders.tasks.nightly_report", "schedule": crontab(hour=2)},
}
CELERY_TASK_ROUTES = {"orders.tasks.*": {"queue": "orders"}}
