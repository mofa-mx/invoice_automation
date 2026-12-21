"""Daily 08:00 WIB summary scheduler powered by APScheduler (FR-9)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from invoice_automation.db import DailySummaryData, InvoiceRepositoryProtocol
from invoice_automation.notify import TelegramNotifier

logger = logging.getLogger(__name__)

DAILY_SUMMARY_JOB_ID = "daily_invoice_summary"
DEFAULT_SUMMARY_HOUR = 8
DEFAULT_SUMMARY_MINUTE = 0
DEFAULT_TIMEZONE = "Asia/Jakarta"


async def run_daily_summary(
    repository: InvoiceRepositoryProtocol,
    notifier: TelegramNotifier,
    *,
    tz_name: str = DEFAULT_TIMEZONE,
    due_within_days: int = 7,
    max_due_rows: int = 10,
    now_fn: Callable[[], datetime] | None = None,
) -> DailySummaryData:
    """Compute yesterday's summary in WIB and enqueue Telegram report to whitelisted chats."""
    tz = ZoneInfo(tz_name)
    now_local = (
        now_fn().astimezone(tz)
        if now_fn is not None and now_fn().tzinfo is not None
        else (now_fn().replace(tzinfo=tz) if now_fn is not None else datetime.now(tz))
    )
    report_date = now_local.date() - timedelta(days=1)

    summary = await repository.get_daily_summary(
        report_date=report_date,
        tz_name=tz_name,
        due_within_days=due_within_days,
        max_due_rows=max_due_rows,
        reference_now=now_local,
    )
    sent_count = await notifier.notify_daily_summary(summary, today=now_local.date())
    logger.info(
        "Daily summary enqueued",
        extra={
            "report_date": report_date.isoformat(),
            "processed_count": summary.processed_count,
            "needs_review_count": summary.needs_review_count,
            "upcoming_due_count": len(summary.upcoming_due),
            "chats_enqueued": sent_count,
        },
    )
    return summary


class DailySummaryScheduler:
    """Manages the APScheduler cron job sending daily invoice summaries at 08:00 WIB."""

    def __init__(
        self,
        repository: InvoiceRepositoryProtocol,
        notifier: TelegramNotifier,
        *,
        tz_name: str = DEFAULT_TIMEZONE,
        hour: int = DEFAULT_SUMMARY_HOUR,
        minute: int = DEFAULT_SUMMARY_MINUTE,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._repository = repository
        self._notifier = notifier
        self._tz_name = tz_name
        self._tz = ZoneInfo(tz_name)
        self._hour = hour
        self._minute = minute
        self._now_fn = now_fn
        self._scheduler = AsyncIOScheduler(timezone=self._tz)
        self._configured = False

    def configure(self) -> None:
        """Register the 08:00 WIB daily summary cron job without starting the scheduler."""
        if self._configured:
            return
        trigger = CronTrigger(hour=self._hour, minute=self._minute, timezone=self._tz)
        self._scheduler.add_job(
            self.trigger_now,
            trigger=trigger,
            id=DAILY_SUMMARY_JOB_ID,
            name="Ringkasan Harian Invoice 08:00 WIB",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )
        self._configured = True

    def start(self) -> None:
        """Configure and start the APScheduler instance."""
        self.configure()
        if not self._scheduler.running:
            self._scheduler.start()
            logger.info(
                "Daily summary scheduler started",
                extra={"hour": self._hour, "minute": self._minute, "timezone": self._tz_name},
            )

    def shutdown(self, *, wait: bool = False) -> None:
        """Shut down the APScheduler instance cleanly."""
        if self._scheduler.running:
            self._scheduler.shutdown(wait=wait)

    def get_job_trigger(self) -> CronTrigger | None:
        """Return the configured CronTrigger for inspection/testing."""
        self.configure()
        job = self._scheduler.get_job(DAILY_SUMMARY_JOB_ID)
        if job is None:
            return None
        trigger = job.trigger
        return trigger if isinstance(trigger, CronTrigger) else None

    async def trigger_now(self) -> DailySummaryData:
        """Execute the daily summary job immediately."""
        return await run_daily_summary(
            self._repository,
            self._notifier,
            tz_name=self._tz_name,
            now_fn=self._now_fn,
        )
