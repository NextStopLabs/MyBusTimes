import logging

from celery import shared_task
from django.conf import settings
from django.core.management import call_command

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    max_retries=3,
    default_retry_delay=300,
    autoretry_for=(Exception,),
    retry_kwargs={"max_retries": 3},
)
def clean_old_simple_history(self=None):
    """Delete django-simple-history records older than the retention window.

    Uses simple-history's built-in ``clean_old_history --auto`` command,
    which scans every model tracked by HistoricalRecords and deletes rows
    with ``history_date`` older than ``SIMPLE_HISTORY_RETENTION_DAYS``
    (default 30 days / ~1 month).

    Runs daily via CELERY_BEAT_SCHEDULE.
    """
    days = getattr(settings, "SIMPLE_HISTORY_RETENTION_DAYS", 30)
    logger.info("Cleaning simple-history records older than %s days", days)
    call_command("clean_old_history", auto=True, days=days)
    logger.info("Finished cleaning simple-history records older than %s days", days)
