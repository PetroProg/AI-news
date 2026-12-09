import asyncio
import logging
import httpx
from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.session import async_session_maker
from app.database.models import ReportType, SourceType
from app.collectors.rss import RSSCollector
from app.collectors.telegram import TelegramCollector
from app.collectors.instagram import InstagramCollector
from app.services.ingestion import IngestionService
from app.services.processing import ProcessingService
from app.services.summarizer import SummarizerService
from app.services.report import ReportBuilderService
from app.ai.client import get_ai_client
from app.bot.utils import send_wake_on_lan, send_remote_sleep, split_message

logger = logging.getLogger("news_ai.orchestrator")


class PipelineOrchestrator:
    """Orchestrates end-to-end autonomous news collection, AI analysis and dispatch."""

    def __init__(self, bot: Bot | None = None):
        self.bot = bot

    async def run_full_pipeline(self, report_type: ReportType = ReportType.MORNING) -> None:
        """Executes the complete autonomous pipeline from WoL to Telegram dispatch."""
        logger.info("==================================================")
        logger.info("  STARTING AUTONOMOUS PIPELINE: %s", report_type.value.upper())
        logger.info("  (Local GPU machine usage is DISABLED)")
        logger.info("==================================================")

        async with async_session_maker() as session:
            # 3. Collection Phase (RSS + Telegram)
            ingestion = IngestionService(session=session)

            # Curated Developer & Programming Language Sources
            rss_sources = [
                ("Хабр: Разработка", "https://habr.com/ru/rss/hub/programming/all/?fl=ru"),
                ("Хабр: Python", "https://habr.com/ru/rss/hub/python/all/?fl=ru"),
                ("Хабр: Rust", "https://habr.com/ru/rss/hub/rust/all/?fl=ru"),
                ("Хабр: Golang", "https://habr.com/ru/rss/hub/go/all/?fl=ru"),
                ("Хабр: C++", "https://habr.com/ru/rss/hub/cpp/all/?fl=ru"),
                ("Tproger: Главное", "https://tproger.ru/feed/"),
                ("Python Software Foundation", "https://blog.python.org/feeds/posts/default"),
                ("The Go Blog", "https://go.dev/blog/feed.atom"),
                ("Official Rust Blog", "https://blog.rust-lang.org/feed.xml"),
                ("OpenNET Linux News", "https://www.opennet.ru/opennews/opennews_all.rss"),
                ("ByteByteGo: System Design", "https://www.youtube.com/feeds/videos.xml?channel_id=UCZgt6AzoyjslHTC9dz0UoTw"),
                ("Fireship: Code & Tech", "https://www.youtube.com/feeds/videos.xml?channel_id=UCsBjURrPoezykLs9EqgamOA"),
                ("Украинская правда", "https://www.pravda.com.ua/rss/"),
                ("LIGA.net", "https://news.liga.net/ua/all/rss.xml"),
                ("Formula 1 Official RSS", "https://www.formula1.com/en/latest/all.xml"),
                ("SkySports Football", "https://www.skysports.com/rss/11095"),
                ("BBC Sport Football", "https://feeds.bbci.co.uk/sport/football/rss.xml"),
                ("The Guardian Football", "https://www.theguardian.com/football/rss"),
                ("Хабр: DevOps", "https://habr.com/ru/rss/hub/devops/all/?fl=ru"),
                ("Хабр: Linux", "https://habr.com/ru/rss/hub/linux/all/?fl=ru"),
                ("3DNews", "https://3dnews.ru/news/rss/"),
                ("iXBT", "https://www.ixbt.com/export/news.rss"),
                ("The Verge", "https://www.theverge.com/rss/index.xml"),
            ]
            for name, feed_url in rss_sources:
                try:
                    collector = RSSCollector(source_name=name, source_url=feed_url)
                    await ingestion.run_collector(collector, source_type=SourceType.RSS)
                except Exception as exc:
                    logger.error("Error collecting RSS '%s': %s", name, exc)
                    await session.rollback()

            # Telegram Developer & Tech Channels
            tg_channels = [
                "tproger_official",
                "proglib",
                "zen_of_python",
                "golang_tg",
                "rust_tg",
                "habr_com",
                "ai_newz",
                "devops_def",
                "newcsgo",
                "ClashRoyalePin",
                "NovynaUKR",
                "newsbarca",
                "champ_football",
                "transferyi",
            ]
            for ch in tg_channels:
                try:
                    collector = TelegramCollector(channel_username=ch, limit=50)
                    await ingestion.run_collector(collector, source_type=SourceType.TELEGRAM)
                except Exception as exc:
                    logger.error("Error collecting Telegram channel @%s: %s", ch, exc)
                    await session.rollback()

            # Instagram Swiss Channels via RSS-Bridge
            ig_accounts = ["rtsinfo", "rtsarchives", "blick_media", "20minutesonline"]
            for acc in ig_accounts:
                try:
                    collector = InstagramCollector(username=acc, limit=15, language="fr")
                    await ingestion.run_collector(collector, source_type=SourceType.CUSTOM)
                except Exception as exc:
                    logger.error("Error collecting Instagram account @%s: %s", acc, exc)
                    await session.rollback()

            # 4. Cleaning & Deduplication Phase
            try:
                processing = ProcessingService(session=session)
                await processing.process_collected_articles()
            except Exception as proc_err:
                logger.error("Error during processing/deduplication: %s", proc_err)
                await session.rollback()

            # 5. AI Summarization Phase (Google Gemini / AI Engine)
            logger.info("Starting AI Summarization Phase (Provider: %s)...", settings.AI_PROVIDER)
            try:
                summarizer = SummarizerService(session=session)
                await summarizer.summarize_pending_articles(limit=25)
            except Exception as sum_err:
                logger.error("Error during AI summarization: %s", sum_err)

            # 6. Report Compilation Phase
            builder = ReportBuilderService(session=session)
            # Morning covers overnight (18h), Evening covers workday (14h)
            hours_back = 18 if report_type == ReportType.MORNING else 14
            report = await builder.build_digest(report_type=report_type, hours_back=hours_back)
            if not report:
                logger.info("No articles in %dh window, expanding search to 24h...", hours_back)
                report = await builder.build_digest(report_type=report_type, hours_back=24)

            # 7. Dispatch to Telegram
            if report and self.bot and settings.TELEGRAM_ADMIN_CHAT_ID:
                logger.info("Dispatching compiled report ID %d to Telegram admin chat...", report.id)
                chunks = split_message(report.content_markdown)
                for chunk in chunks:
                    try:
                        await self.bot.send_message(
                            chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
                            text=chunk,
                            parse_mode="Markdown",
                            disable_web_page_preview=True
                        )
                    except Exception:
                        await self.bot.send_message(
                            chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
                            text=chunk,
                            disable_web_page_preview=True
                        )
                logger.info("Digest successfully delivered to Telegram.")
            elif not report:
                logger.info("No articles met threshold for scheduled digest. Nothing sent.")

        logger.info("Autonomous pipeline finished.")
