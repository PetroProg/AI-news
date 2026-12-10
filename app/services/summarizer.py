import asyncio
import io
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai.client import BaseAIClient, get_ai_client
from app.processing.cleaner import ContentCleaner
from app.database.models import Article, ArticleStatus, Category, Summary

logger = logging.getLogger("news_ai.services.summarizer")

UKRAINE_PRIORITY_KEYWORDS = [
    "дніпро", "днепр", "дніпров", "оон", "нато", "nato", "тцк", "блекаут", "блэкаут",
    "збито", "сбито", "підсумки атаки", "итоги атаки", "повітряні сили", "воздушные силы", "генштаб"
]

PRIORITY_KEYWORDS = ["simple", "s1mple", "navi", "bcgame", "bc.game", "fut"]
CS_UPDATE_KEYWORDS = [
    "вышло обновление", "вышел патч", "крупное обновление", "огромное обновление",
    "большое обновление", "масштабное обновление", "ночной патч", "ночная обнова",
    "патчноут", "в cs2 вышло", "в cs:go вышло", "cs2 update", "release notes",
    "в файлах игры нашли", "в файлах игры появилась", "в файлах игры появились"
]
CS_FINAL_KEYWORDS = [
    "победитель финала", "победители финала", "победитель гранд-финала", "победители гранд-финала",
    "победил в финале", "победили в финале", "победил в гранд-финале", "победили в гранд-финале",
    "победитель турнира", "победители турнира", "выиграл турнир", "выиграли турнир",
    "выиграл финал", "выиграли финал", "выиграл гранд-финал", "выиграли гранд-финал",
    "забрал финал", "забрали финал", "забрал гранд-финал", "забрали гранд-финал",
    "стал чемпионом", "стали чемпионами", "чемпионы турнира", "чемпион турнира",
    "забрал кубок", "забрали кубок", "поднял кубок", "подняли кубок",
    "забрал трофей", "забрали трофей", "поднял трофей", "подняли трофей",
    "чемпионы starladder", "чемпион starladder", "чемпионы major", "чемпион major",
    "гранд-финал", "гранд финал", "grand final", "tournament winner", "crowned champions"
]
GAMING_INDICATORS = [
    "csgo", "cs3", "clashroyalepin", "hltv", "игры", "киберспорт",
    "cs2", "cs:go", "starladder", "vitality", "navi", "s1mple", "m0nesy",
    "donk", "zywoo", "clash royale", "bcgame", "fut", "blast", "esl"
]

SWISS_PRIORITY_KEYWORDS = [
    "vaud", "lausanne", "fribourg", "palezieux", "palézieux", "oron", "renens",
    "bern", "berne", "geneve", "genève", "cff", "sbb", "infomaniak", "etml"
]

BASE_DIR = Path(__file__).resolve().parent.parent.parent
MEDIA_DIR = BASE_DIR / "media"
VISION_MAX_TEXT_LEN = 120
VISION_MAX_IMAGE_DIM = 1024
VISION_MAX_FILE_BYTES = 15 * 1024 * 1024
VISION_MAX_IMAGE_PIXELS = 25_000_000
VISION_ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
_IMG_SRC_RE = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', re.IGNORECASE)
_VIDEO_TAG_RE = re.compile(r'<video\b', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r'<[^>]+>')


def extract_short_post_image(
    raw_content: Optional[str],
    cleaned_content: Optional[str] = None,
    media_dir: Path = MEDIA_DIR,
    max_text_len: int = VISION_MAX_TEXT_LEN,
    max_dim: int = VISION_MAX_IMAGE_DIM,
) -> Optional[tuple[str, bytes]]:
    """Return resized JPEG bytes for short posts with a local /media/ image.

    Skips long text posts, video posts (thumbnails), remote URLs, and invalid paths.
    """
    if not raw_content or _VIDEO_TAG_RE.search(raw_content):
        return None

    if cleaned_content and cleaned_content.strip():
        plain_text = cleaned_content.strip()
    else:
        stripped = _HTML_TAG_RE.sub(" ", raw_content)
        plain_text = re.sub(r"\s+", " ", stripped.replace("*", "").replace("_", "")).strip()

    if len(plain_text) > max_text_len:
        return None

    match = _IMG_SRC_RE.search(raw_content)
    if not match:
        return None

    src = match.group(1).strip()
    if not src.startswith("/media/") or "\x00" in src:
        return None

    rel_path = src[len("/media/"):].lstrip("/")
    if not rel_path:
        return None

    try:
        media_root = media_dir.resolve()
        img_path = (media_root / rel_path).resolve()
        if not img_path.is_relative_to(media_root):
            logger.warning("Blocked path traversal attempt in vision image src: %s", src)
            return None
        if img_path.suffix.lower() not in VISION_ALLOWED_EXTENSIONS:
            return None
        if not img_path.is_file():
            return None
        file_size = img_path.stat().st_size
        if file_size <= 0 or file_size > VISION_MAX_FILE_BYTES:
            logger.warning("Skipping vision image '%s' due to invalid size (%d bytes)", src, file_size)
            return None

        with Image.open(img_path) as img:
            if img.width * img.height > VISION_MAX_IMAGE_PIXELS:
                logger.warning("Skipping oversized vision image '%s' (%dx%d)", src, img.width, img.height)
                return None
            rgb_img = img.convert("RGB")
            if max(rgb_img.size) > max_dim:
                rgb_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb_img.save(buf, format="JPEG", quality=85, optimize=True)
            return ("image/jpeg", buf.getvalue())
    except Exception as exc:
        logger.warning("Failed to prepare vision image '%s': %s", src, exc)
        return None



class SummarizerService:
    """Orchestrates LLM summarization, scoring, and categorical classification."""

    def __init__(self, session: AsyncSession, ai_client: Optional[BaseAIClient] = None) -> None:
        self.session = session
        self.ai_client = ai_client or get_ai_client()

    CATEGORY_ALIASES = {
        "мировая политика": "world-politics",
        "политика": "world-politics",
        "мир": "world-politics",
        "world": "world-politics",
        "новости мира": "world-politics",
        "международные": "world-politics",
        "футбол": "football",
        "football": "football",
        "спорт": "football",
        "f1": "f1",
        "формула 1": "f1",
        "формула-1": "f1",
        "cs": "cs2",
        "cs2": "cs2",
        "counter-strike": "cs2",
        "киберспорт": "cs2",
        "кибербезопасность": "кибербезопасность",
        "security": "кибербезопасность",
        "швейцария": "swiss",
        "swiss": "swiss",
        "украина": "украина",
        "ukraine": "украина",
        "it": "it",
        "devops": "devops-and-linux",
        "linux": "devops-and-linux",
        "ai": "ai-and-нейросети",
        "нейросети": "ai-and-нейросети",
    }

    async def get_or_create_category(self, name: str) -> Category:
        """Find or create a topic category, safely resolving aliases and avoiding duplicate constraints."""
        clean_name = name.strip() or "IT"
        lower_name = clean_name.lower()
        slug = self.CATEGORY_ALIASES.get(lower_name, lower_name.replace(" ", "-").replace("&", "and"))

        # 1. Search by slug OR by exact name OR case-insensitive name
        stmt = select(Category).where(
            (Category.slug == slug) | 
            (func.lower(Category.name) == lower_name) |
            (Category.name == clean_name)
        )
        res = await self.session.execute(stmt)
        category = res.scalars().first()

        if not category:
            # 2. Check if alias matches any category slug
            alias_slug = self.CATEGORY_ALIASES.get(lower_name)
            if alias_slug:
                stmt_alias = select(Category).where(Category.slug == alias_slug)
                res_alias = await self.session.execute(stmt_alias)
                category = res_alias.scalars().first()

        if not category:
            try:
                category = Category(name=clean_name, slug=slug)
                self.session.add(category)
                await self.session.flush()
            except Exception as exc:
                logger.warning("Integrity conflict creating category '%s' (slug '%s'): %s. Re-fetching existing category...", clean_name, slug, exc)
                await self.session.rollback()
                stmt_fallback = select(Category).where(
                    (Category.slug == slug) | 
                    (func.lower(Category.name) == lower_name) |
                    (Category.name == clean_name)
                )
                res_fallback = await self.session.execute(stmt_fallback)
                category = res_fallback.scalars().first()
                if not category:
                    res_it = await self.session.execute(select(Category).where(Category.slug == "it"))
                    category = res_it.scalars().first()

        return category

    async def summarize_pending_articles(self, limit: int = 25) -> int:
        """Fetch pending PROCESSED articles and run them through AI analysis.
        
        Args:
            limit: Maximum number of articles to process in one batch.
        """
        cand_stmt = (
            select(Article)
            .options(selectinload(Article.source), selectinload(Article.summary))
            .where(Article.status == ArticleStatus.PROCESSED)
            .order_by(Article.published_at.desc())
            .limit(200)
        )
        cand_res = await self.session.execute(cand_stmt)
        candidates = list(cand_res.scalars().all())

        def article_priority_weight(a: Article) -> int:
            t = ((a.title or "") + " " + (a.raw_content or "")).lower()
            if any(op in t for op in ["winners and losers", "winners & losers", "победители и проигравшие", "победителей и проигравших", "power rankings", "беттер", "ставки на", "лучшие и худшие"]):
                return -50
            if any(uk in t for uk in ["вышло обновление", "вышел патч", "огромное обновление", "крупное обновление", "ночной патч", "cs2 update", "release notes"]):
                return 100
            if any(fk in t for fk in ["чемпион", "победитель", "гранд-финал", "выиграл турнир"]):
                return 80
            if any(fb in t for fb in ["барселона", "barcelona", "барса", "месси", "messi", "класико", "clasico", "лига чемпионов", "champions league", "ла лига", "laliga", "here we go"]):
                return 85
            if any(sk in t for sk in SWISS_PRIORITY_KEYWORDS):
                return 75
            if any(pk in t for pk in ["s1mple", "simple", "navi", "дніпро", "днепр", "нато", "оон"]):
                return 60
            if any(dk in t for dk in ["#дайджест", "утренний дайджест", "вечерний дайджест", "новости дня", "главное за день"]):
                return -50
            return 10

        candidates.sort(key=lambda a: (article_priority_weight(a), a.published_at), reverse=True)
        articles = candidates[:limit]

        if not articles:
            logger.info("No articles waiting for AI summarization.")
            return 0

        logger.info("Starting AI summarization batch for %d articles...", len(articles))
        summarized_count = 0

        # Rate limiting guard: Gemini free-tier allows max 15 RPM.
        # Enforcing a minimum 6.0s interval between requests guarantees <= 10.0 RPM, leaving headroom for quizzes/other tools.
        is_gemini = "gemini" in getattr(self.ai_client, "model", "").lower()
        min_request_interval = 6.0 if is_gemini else 0.5
        last_request_time = 0.0

        # Fetch recent summarized articles for cross-article context to prevent contradictions
        recent_stmt = (
            select(Article)
            .options(selectinload(Article.source), selectinload(Article.summary))
            .where(Article.status.in_([ArticleStatus.SUMMARIZED, ArticleStatus.REPORTED]))
            .order_by(Article.published_at.desc())
            .limit(15)
        )
        recent_res = await self.session.execute(recent_stmt)
        recent_summarized = list(recent_res.scalars().all())

        running_context_items: list[tuple[int, str, str]] = []
        for ra in recent_summarized:
            r_src = (ra.source.name if ra.source else "").lower()
            r_sum = ra.summary.short_summary if ra.summary else ""
            r_line = f"- [{ra.source.name if ra.source else 'News'}] {ra.title}" + (f" ({r_sum})" if r_sum else "")
            running_context_items.append((ra.id, r_src, r_line[:220]))

        batch_raw_items: list[tuple[int, str, str]] = []
        for ba in articles:
            b_src = (ba.source.name if ba.source else "").lower()
            b_snippet = ((ba.cleaned_content or ba.raw_content or "").replace("\n", " ").strip())[:140]
            b_line = f"- [{ba.source.name if ba.source else 'News'}] {ba.title}: {b_snippet}"
            batch_raw_items.append((ba.id, b_src, b_line[:220]))

        for article in articles:
            source_name = article.source.name if article.source else ""
            source_url = article.source.url if article.source else ""
            combined_source = (source_name + " " + source_url).lower()

            # Build relevant context for this article (prioritize same-source sibling/recent items)
            src_lower = source_name.lower()
            same_src_lines = [
                line for aid, s_name, line in (running_context_items + batch_raw_items)
                if aid != article.id and s_name == src_lower
            ]
            other_lines = [
                line for aid, s_name, line in running_context_items
                if aid != article.id and s_name != src_lower
            ]
            # Deduplicate preserving order and cap at 10 context items
            seen_lines: set[str] = set()
            context_lines: list[str] = []
            for line in (same_src_lines + other_lines):
                if line not in seen_lines:
                    seen_lines.add(line)
                    context_lines.append(line)
                if len(context_lines) >= 10:
                    break
            recent_context_str = "\n".join(context_lines) if context_lines else None

            # Ensure minimum interval between AI calls (prevents exceeding 15 RPM)
            elapsed = time.monotonic() - last_request_time
            if elapsed < min_request_interval:
                await asyncio.sleep(min_request_interval - elapsed)
            last_request_time = time.monotonic()

            logger.info("Analyzing article ID %d: '%s' (Source: %s)...", article.id, article.title[:35], source_name)

            vision_image = await asyncio.to_thread(
                extract_short_post_image,
                article.raw_content,
                article.cleaned_content,
            )
            analysis = await self.ai_client.analyze_article(
                title=article.title,
                text=article.cleaned_content or article.raw_content,
                source_name=source_name,
                recent_context=recent_context_str,
                image_data=vision_image,
            )

            if not analysis:
                logger.warning("AI analysis returned None for article ID %d, skipping.", article.id)
                continue

            # Deterministic Category Assignment
            title_lower = (article.title or "").lower()
            content_lower = (article.cleaned_content or article.raw_content or "").lower()

            # Football Source & Keyword detection
            is_football_source = any(k in combined_source for k in [
                "skysports_football", "bbc_football", "guardian_football",
                "newsbarca", "champ_football", "transferyi", "football", "sportsru_football"
            ]) and not any(k in combined_source for k in ["f1", "formula1", "motorsport"])

            is_football = is_football_source or (
                analysis.category and any(k in analysis.category.lower() for k in ["футбол", "football"])
            )

            is_gaming = not is_football and (
                any(k in combined_source for k in ["csgo", "cs3", "clashroyalepin", "hltv", "киберспорт"]) or
                any(k in title_lower for k in GAMING_INDICATORS)
            )

            ukr_core_indicators = [
                "украин", "україна", "киев", "київ", "днепр", "дніпро", "всу", "зеленск",
                "покровск", "харьков", "харків", "одесс", "одес", "запорож", "купянск", "курск",
                "шахед", "обстрел", "фронт", "оккупант", "прилет", "сырск", "залужн", "порошенк", "ермак", "генштаб",
                "дрон", "бпла", "пво"
            ]
            world_politics_indicators = [
                "трамп", "trump", "байден", "biden", "харрис", "harris", "пентагон", "белый дом",
                "конгресс сша", "сенат сша", "new york times", "politico", "республиканц", "демократ",
                "макрон", "шольц", "мерц", "бундестаг", "стармер", "великобритани", "франци", "германи",
                "орбан", "венгри", "фицо", "словаки", "вучич", "серби", "белград", "израиль", "нетаньяху",
                "сектор газа", "хамас", "хезболла", "ливан", "бейрут", " иран", "ирана", "иране", "ирану", "ираном", "иранск",
                "тегеран", "пезешкиан", "китай", "пекин", "си цзиньпин", "тайвань", "кндр", "северная корея", "южная корея",
                "пхеньян", "сеул", "ким чен", "египет", "датск", "дания ", " дании", "рубио", "госдеп", "латви", "чехия", "чешск", "чехии",
                "космос", "астроном", "магнетар", "телескоп", "nasa", "spacex", "starship", "орбита", "галактик", "вселенн", "экзопланет", "джеймс уэбб", "хаббл", "einstein probe"
            ]

            has_ukr_core = any(k in title_lower or k in content_lower for k in ukr_core_indicators)
            is_ukr_source = any(k in combined_source for k in ["pravda.com.ua", "liga.net", "novynaukr", "украин", "украина", "україна"])

            is_tech = (
                (analysis.category and any(k in analysis.category.lower() for k in ["технолог", "technology", "робот", "robot", "гаджет", "gadget", "железо", "hardware"])) or
                any(k in title_lower for k in [
                    "смартфон", "телефон", "складн", "айфон", "iphone", "ipad", "macbook",
                    "huawei", "xiaomi", "samsung", "honor", "vivo", "oppo", "realme", "oneplus", "pixel",
                    "гаджет", "девайс", "планшет", "умные часы", "смарт-час", "смарт-очк", "наушник",
                    "ноутбук", "процессор", "видеокарт", "чип", "geforce", "radeon", "rtx", "gtx",
                    "intel", "amd", "nvidia", "qualcomm", "snapdragon", "exynos", "mediatek", "dimensity",
                    "материнск", "монитор", "дисплей", "oled", "amoled", "экран", "ссд", "ssd",
                    "железо", "кулер", "аккумулятор", "батаре", "зарядк", "робот", "робототехник",
                    "boston dynamics", "figure 0", "tesla bot", "optimus", "playstation", "xbox", "nintendo",
                    "рынок смартфонов", "рынок пк", "флагманск", "камера"
                ])
            )

            is_world = not is_tech and (
                (analysis.category and any(k in analysis.category.lower() for k in ["мировая политика", "политика", "мир", "world"])) or
                (any(k in title_lower for k in world_politics_indicators) and not has_ukr_core)
            )

            is_ukraine = not is_world and not is_tech and (
                ("novynaukr" in combined_source) or 
                (analysis.category and "украин" in analysis.category.lower() and (has_ukr_core or is_ukr_source))
            )

            # Safety guard: if LLM categorized as Ukraine but it has NO Ukraine indicators and source is NOT Ukrainian -> route to 'Мир' or 'Технологии'
            if not is_ukraine and not is_world and not is_tech and (analysis.category and "украин" in analysis.category.lower()) and not has_ukr_core and not is_ukr_source:
                is_world = True

            is_swiss = any(acc in combined_source for acc in ["rtsinfo", "rtsarchives", "blick_media", "20minutesonline", "instagram"]) or \
                       (analysis.category and "swiss" in analysis.category.lower())

            if is_football:
                is_gaming = False
                is_world = False
                is_tech = False
                is_ukraine = False

            if is_swiss:
                chosen_category = "Swiss"
            elif is_football:
                chosen_category = "Футбол"
            elif is_gaming or (analysis.category and analysis.category.lower() in ["игры & киберспорт", "игры и киберспорт", "gaming", "cs2"]):
                chosen_category = "CS2"
            elif (analysis.category and any(k in analysis.category.lower() for k in ["ai", "нейро", "интеллект", "llm", "машинн", "ml"])) or ("huggingface" in combined_source):
                chosen_category = "AI & Нейросети"
            elif (analysis.category and any(k in analysis.category.lower() for k in ["linux", "devops", "opennet", "инфраструктур", "сервер"])) or ("opennet" in combined_source):
                chosen_category = "DevOps & Linux"
            elif is_tech:
                chosen_category = "Технологии"
            elif is_world:
                chosen_category = "Мир"
            elif is_ukraine:
                chosen_category = "Украина"
            elif analysis.category and analysis.category.lower() in ["it & аналитика", "it-аналитик", "development", "programming", "разработка", "код"]:
                chosen_category = "IT"
            else:
                chosen_category = analysis.category or "Технологии"
                # Safety check: never allow gaming articles in IT
                if ("it" in chosen_category.lower() or "аналитик" in chosen_category.lower() or "dev" in chosen_category.lower()):
                    if any(k in title_lower for k in GAMING_INDICATORS):
                        chosen_category = "CS2"

            category = await self.get_or_create_category(chosen_category)
            article.category_id = category.id

            # Priority keyword boost & meme guard
            score = float(analysis.importance_score)
            text_for_check = title_lower + " " + content_lower
            MEME_SARCASM_STOPS = ["тир-2", "тир 2", "cs.money", "розыгрыш", "бесплатно", "скины", "скин ", "рулетк", "щитпост", "удивительном мире", "случайно перешел", "случайно перешёл", "перешел играть за", "перешёл играть за", "на сервере", "committed suicide", "рофл", "курьез", "курьёз", "забавный момент", "прикол", "фейл"]
            is_meme_or_ad = any(stop in text_for_check for stop in MEME_SARCASM_STOPS)
            if is_meme_or_ad and score > 4.0:
                score = 3.0
                logger.info("Article ID %d detected as meme/ad/sarcasm. Reduced score to %.1f", article.id, score)

            OPINION_LISTICLE_STOPS = [
                "победители и проигравшие", "победителей и проигравших", "winners and losers", "winners & losers",
                "power rankings", "рейтинг силы", "рейтинги силы", "кто впечатлил", "кто разочаровал",
                "уроки для беттеров", "уроков для беттеров", "для беттеров", "ставки на", "советы по ставкам",
                "лучшие и худшие", "худшие и лучшие", "who impressed", "takeaways from", "главные выводы",
                "итоги уикенда от", "по мнению lawrence", "по мнению обозревателя", "по мнению журналиста",
                "season ticket", "southwell", "hereford", "wolverhampton"
            ]
            sum_lower = (analysis.short_summary or "").lower()
            is_opinion_or_listicle = any(stop in text_for_check for stop in OPINION_LISTICLE_STOPS) or \
                                     any(stop in sum_lower for stop in ["по мнению lawrence", "по мнению обозревателя", "по мнению журналиста", "выиграли и проиграли на"])
            if is_opinion_or_listicle:
                score = min(score, 3.0)
                logger.info("Article ID %d detected as subjective opinion/listicle without context. Reduced score to %.1f", article.id, score)

            is_ukr_micro_alert = False
            if chosen_category == "Украина":
                is_ukr_micro_alert = any(ping in text_for_check for ping in [
                    "курсом на", "курс на", "напрямку", "в напрямку", "в сторону", "в направлении",
                    "летить дрон", "летит дрон", "тривога в", "тревога в", "загроза балістики", "угроза баллистики",
                    "чисто в", "відбій", "отбой", "пуски шахедів", "пуски шахедов"
                ]) and len(text_for_check) < 300
                if is_ukr_micro_alert:
                    score = min(score, 5.0)

            has_ukr_priority = chosen_category == "Украина" and not is_ukr_micro_alert and any(kw in text_for_check for kw in UKRAINE_PRIORITY_KEYWORDS)
            has_priority = (any(kw in text_for_check for kw in PRIORITY_KEYWORDS) or has_ukr_priority) and not is_ukr_micro_alert
            is_digest = any(d in text_for_check for d in ["#дайджест", "дайджест", "утренний дайджест", "вечерний дайджест", "новости дня", "главное за день", "итоги недели", "итоги дня", "ура, воскресенье"])
            if is_digest:
                score = 3.0
                logger.info("Article ID %d detected as channel digest/compilation. Reduced score to 3.0", article.id)

            is_cs_update = is_gaming and any(uk in text_for_check for uk in CS_UPDATE_KEYWORDS) and not is_digest
            is_round_only = any(r in text_for_check for r in ["финальный раунд", "финальном раунде", "финального раунда", "финальные раунды"])
            is_final_or_winner = is_gaming and not is_digest and not is_round_only and any(kw in text_for_check for kw in CS_FINAL_KEYWORDS)

            has_swiss_priority = (chosen_category == "Swiss") and any(kw in text_for_check for kw in SWISS_PRIORITY_KEYWORDS)

            WOMEN_FOOTBALL_KEYWORDS = [
                "женск", "женщин", "womens", "women's", "female", "wsl", "lionesses", "жфк"
            ]
            is_women_football = any(w in text_for_check for w in WOMEN_FOOTBALL_KEYWORDS)
            if is_women_football and (chosen_category == "Футбол" or is_football):
                score = 1.0
                logger.info("Article ID %d detected as women's football. Forced score to 1.0", article.id)

            is_top_football = (chosen_category == "Футбол") and not is_women_football and any(kw in text_for_check for kw in [
                "лига чемпионов", "champions league", "класико", "clasico", "эль-класико",
                "барселон", "barcelona", "месси", "messi", "ямаль", "yamal", "here we go",
                "золотой мяч", "ballon d'or", "трансфер", "transfer", "реал мадрид", "real madrid",
                "манчестер", "manchester", "арсенал", "arsenal", "бавария", "bayern", "псж", "psg",
                "гвардиола", "guardiola", "флик", "flick", "ла лига", "laliga", "апл", "premier league"
            ])

            if is_cs_update and not is_meme_or_ad and score >= 4.5:
                score = 9.5
                logger.info("Article ID %d matched CS2 game update/patch! Set top score to %.1f", article.id, score)
            elif is_final_or_winner and not is_meme_or_ad and score >= 6.0:
                score = max(score, 9.0)
                logger.info("Article ID %d matched CS:GO finals/winner! Set score to %.1f", article.id, score)
            elif has_swiss_priority and not is_meme_or_ad:
                score = max(score, 8.5)
                logger.info("Article ID %d matched Swiss priority keywords! Set score to %.1f", article.id, score)
            elif is_top_football and score >= 6.0 and not is_meme_or_ad and not is_digest:
                score = min(10.0, max(score, 8.0))
                logger.info("Article ID %d matched top football priority! Boosted score to %.1f", article.id, score)
            elif has_priority and not is_meme_or_ad and not is_digest and score >= 5.5:
                score = min(10.0, max(score, 8.5))
                logger.info("Article ID %d matched priority keywords! Boosted score to %.1f", article.id, score)

            # Title handling: keep original without Russian translation if Swiss
            if chosen_category == "Swiss":
                article.title = ContentCleaner.clean_title(article.title)
            else:
                orig_title = (article.title or "").strip()
                is_ukr_source = (category.name == "Украина") or ("novynaukr" in combined_source)
                has_ukrainian = any(c in "ієїґІЄЇҐ" for c in orig_title)
                cyrillic_count = sum(1 for c in orig_title.lower() if ('а' <= c <= 'я') or c == 'ё')
                is_placeholder = orig_title.lower() in ["", "новость", "news", "без заголовка"]
                needs_translation = is_ukr_source or has_ukrainian or (cyrillic_count < 3) or is_placeholder
                vision_title_override = vision_image is not None

                if (needs_translation or vision_title_override) and analysis.russian_title and len(analysis.russian_title.strip()) > 3:
                    article.title = ContentCleaner.clean_title(analysis.russian_title)
                else:
                    article.title = ContentCleaner.clean_title(orig_title)

                if is_ukr_source and any(c in "ієїґІЄЇҐ" for c in (article.title or "")) and analysis.short_summary:
                    first_sent = analysis.short_summary.split('.')[0].strip()
                    if len(first_sent) > 10 and not any(c in "ієїґІЄЇҐ" for c in first_sent):
                        article.title = ContentCleaner.clean_title(first_sent)

            # Prepend newly summarized article to running context so subsequent batch items see it
            new_ctx_line = f"- [{source_name or 'News'}] {article.title} ({analysis.short_summary})"[:220]
            running_context_items.insert(0, (article.id, src_lower, new_ctx_line))

            article.importance_score = score

            try:
                # Upsert check to prevent UniqueViolationError on retries
                target_summary = article.summary
                if not target_summary:
                    stmt_sum = select(Summary).where(Summary.article_id == article.id)
                    res_sum = await self.session.execute(stmt_sum)
                    target_summary = res_sum.scalar_one_or_none()

                if target_summary:
                    target_summary.short_summary = analysis.short_summary
                    target_summary.why_it_matters = analysis.why_it_matters
                    target_summary.key_points = analysis.key_points
                    target_summary.model_used = self.ai_client.model
                    if analysis.prompt_tokens is not None:
                        target_summary.prompt_tokens = analysis.prompt_tokens
                    if analysis.completion_tokens is not None:
                        target_summary.completion_tokens = analysis.completion_tokens
                    logger.info("Updated existing summary for article ID %d", article.id)
                else:
                    summary_record = Summary(
                        article_id=article.id,
                        short_summary=analysis.short_summary,
                        why_it_matters=analysis.why_it_matters,
                        key_points=analysis.key_points,
                        model_used=self.ai_client.model,
                        prompt_tokens=analysis.prompt_tokens,
                        completion_tokens=analysis.completion_tokens,
                    )
                    self.session.add(summary_record)

                article.status = ArticleStatus.SUMMARIZED
                summarized_count += 1
                await self.session.commit()
                logger.info("Saved summary for article ID %d (Cat: %s, Score: %.1f)", article.id, chosen_category, score)
            except Exception as save_exc:
                await self.session.rollback()
                logger.error("Failed to commit summary for article ID %d: %s", article.id, save_exc)

        logger.info("Batch completed: %d articles successfully summarized.", summarized_count)
        return summarized_count
