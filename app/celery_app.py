import os

from celery import Celery

celery_app = Celery(
    "orderflow",
    broker=os.getenv(
        "ORDERFLOW_CELERY_BROKER_URL",
        "redis://127.0.0.1:6380/0",
    ),
    backend=os.getenv(
        "ORDERFLOW_CELERY_RESULT_BACKEND",
        "redis://127.0.0.1:6380/1",
    ),
    include=["app.tasks", "app.report_tasks"],
)
celery_app.conf.task_default_queue = os.getenv('ORDERFLOW_TASK_QUEUE', 'celery')
