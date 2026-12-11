import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from asyncpg import Pool

from app.config import Config
from app.jobs.notifications import (
    delete_notification,
    send_reminder,
    send_results_notification,
    send_started,
)

logger = logging.getLogger(__name__)

# Результаты аукциона появляются в auction_results не мгновенно после end_at
# (их добирает sfl-collector раз в ~2.5 мин, а сам SFL API отдаёт их с задержкой),
# поэтому wait_and_send_results перепланирует себя по этим паузам.
RESULTS_RETRY_DELAYS_SECONDS = [60, 180, 300, 900, 3600]


async def refresh_auctions_job(
    bot: Bot, pool: Pool, scheduler: AsyncIOScheduler, config: Config
) -> None:
    """
    Перечитывает auctions из БД и перепланирует уведомления.
    Сам список аукционов и результаты из SFL API собирает sfl-collector
    (раз в сутки список, каждые ~2.5 мин результаты) — бот в API не ходит.
    """
    logger.info("Running refresh_auctions_job (DB re-read)")
    try:
        await schedule_all_pending(bot, pool, scheduler, config)
    except Exception:
        logger.exception("schedule_all_pending failed")


async def schedule_all_pending(
    bot: Bot, pool: Pool, scheduler: AsyncIOScheduler, config: Config
) -> None:
    logger.info("schedule_all_pending: called")

    now = datetime.now(timezone.utc)

    rows = await pool.fetch(
        "SELECT auction_id, start_at, end_at FROM auctions "
        "WHERE start_at > now() OR end_at > now()"
    )
    logger.debug("schedule_all_pending: found %s pending auctions", len(rows))

    scheduled_count = 0

    for row in rows:
        auction_id = row["auction_id"]
        start_at = row["start_at"]
        end_at = row["end_at"]

        if _add_job_if_future(
            scheduler,
            job_id=f"reminder_{auction_id}",
            run_date=start_at - timedelta(hours=1),
            now=now,
            func=send_reminder,
            args=(bot, pool, auction_id, config.routerai_api_key),
        ):
            scheduled_count += 1

        if _add_job_if_future(
            scheduler,
            job_id=f"delete_reminder_{auction_id}",
            run_date=start_at - timedelta(minutes=45),
            now=now,
            func=delete_notification,
            args=(bot, pool, auction_id, "reminder_1h"),
        ):
            scheduled_count += 1

        if _add_job_if_future(
            scheduler,
            job_id=f"started_{auction_id}",
            run_date=start_at,
            now=now,
            func=send_started,
            args=(bot, pool, auction_id, config.routerai_api_key),
        ):
            scheduled_count += 1

        if end_at is not None:
            if _add_job_if_future(
                scheduler,
                job_id=f"delete_started_{auction_id}",
                run_date=end_at,
                now=now,
                func=delete_notification,
                args=(bot, pool, auction_id, "started"),
            ):
                scheduled_count += 1

            if _add_job_if_future(
                scheduler,
                job_id=f"results_{auction_id}",
                run_date=end_at + timedelta(seconds=20),
                now=now,
                func=wait_and_send_results,
                args=(bot, pool, auction_id, scheduler, config),
                kwargs={"attempt": 0},
            ):
                scheduled_count += 1

    logger.info(f"schedule_all_pending: scheduled {scheduled_count} jobs total")


def _add_job_if_future(
    scheduler: AsyncIOScheduler,
    job_id: str,
    run_date: datetime,
    now: datetime,
    func,
    args: tuple,
    kwargs: dict | None = None,
) -> bool:
    if run_date <= now:
        logger.debug("Skipping past-due job %s (run_date=%s)", job_id, run_date)
        return False

    scheduler.add_job(
        func,
        trigger="date",
        run_date=run_date,
        id=job_id,
        replace_existing=True,
        args=args,
        kwargs=dict(kwargs or {}),
    )
    return True


async def _results_ready(pool: Pool, auction_id: str) -> bool:
    """Результаты уже в БД (их положил sfl-collector)?"""
    return (
        await pool.fetchval(
            """
            SELECT 1 FROM auction_results WHERE auction_id = $1
              AND participant_count IS NOT NULL AND leaderboard IS NOT NULL
            """,
            auction_id,
        )
        is not None
    )


async def resend_missing_results_notifications(
    bot: Bot, pool: Pool, config: Config
) -> None:
    """
    Страховка на случай, если wait_and_send_results исчерпал ретраи
    (например, sfl-collector был занят историческим бэклогом): досылает
    уведомление для недавно завершившихся аукционов, у которых результаты
    уже в БД, а уведомления 'results' ещё нет.

    Окно «старше 2 часов» гарантирует, что штатная цепочка ретраев
    (максимум ~1.6 ч) уже завершилась и дублей не будет.
    """
    rows = await pool.fetch(
        """
        SELECT r.auction_id
        FROM auction_results r
        JOIN auctions a ON a.auction_id = r.auction_id
        WHERE a.end_at <= now() - interval '2 hours'
          AND a.end_at > now() - interval '3 days'
          AND NOT EXISTS (
              SELECT 1 FROM auction_notifications n
              WHERE n.auction_id = r.auction_id AND n.kind = 'results'
          )
        ORDER BY a.end_at
        """
    )
    for row in rows:
        logger.info(
            "resend_missing_results_notifications: досылаю результаты %s",
            row["auction_id"],
        )
        await send_results_notification(
            bot, pool, row["auction_id"], config.routerai_api_key
        )


async def wait_and_send_results(
    bot: Bot,
    pool: Pool,
    auction_id: str,
    scheduler: AsyncIOScheduler,
    config: Config,
    attempt: int = 0,
) -> None:
    """
    Ждёт появления результатов аукциона в auction_results (их пишет
    sfl-collector) и шлёт уведомление. Нет строки — перепланирует себя
    по RESULTS_RETRY_DELAYS_SECONDS.
    """
    if await _results_ready(pool, auction_id):
        await send_results_notification(bot, pool, auction_id, config.routerai_api_key)
        return

    if attempt >= len(RESULTS_RETRY_DELAYS_SECONDS):
        logger.warning(
            "results not available after max retries: auction_id=%s", auction_id
        )
        return

    delay = RESULTS_RETRY_DELAYS_SECONDS[attempt]
    run_date = datetime.now(timezone.utc) + timedelta(seconds=delay)
    scheduler.add_job(
        wait_and_send_results,
        trigger="date",
        run_date=run_date,
        id=f"results_{auction_id}_retry_{attempt + 1}",
        replace_existing=True,
        args=(bot, pool, auction_id, scheduler, config),
        kwargs={"attempt": attempt + 1},
    )
