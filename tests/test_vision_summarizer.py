"""Unit tests for short-post Gemini Vision image extraction, payload, and clickbait guards."""

import base64
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from app.ai.client import ArticleAnalysisResult, GeminiClient
from app.database.models import ArticleStatus
from app.services.summarizer import SummarizerService, extract_short_post_image


def _make_image_file(path: Path, size: tuple[int, int] = (1600, 1200), fmt: str = "PNG") -> None:
    mode = "RGBA" if fmt.upper() == "PNG" else "RGB"
    color = (20, 40, 80, 255) if mode == "RGBA" else (20, 40, 80)
    img = Image.new(mode, size, color)
    img.save(path, format=fmt)


class TestExtractShortPostImage(unittest.TestCase):
    def test_short_post_with_local_image_is_resized_to_jpeg(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_dir = Path(tmpdir) / "media"
            media_dir.mkdir()
            _make_image_file(media_dir / "tg_newcsgo_109989.png", size=(1600, 1200), fmt="PNG")

            raw = (
                '<img src="/media/tg_newcsgo_109989.png" alt="NAVI" />\n'
                "**NAVI — ЧЕМПИОНЫ PGL SINGAPORE 2026**"
            )
            result = extract_short_post_image(
                raw_content=raw,
                cleaned_content="NAVI — ЧЕМПИОНЫ PGL SINGAPORE 2026",
                media_dir=media_dir,
            )

            self.assertIsNotNone(result)
            mime_type, img_bytes = result
            self.assertEqual(mime_type, "image/jpeg")
            with Image.open(io.BytesIO(img_bytes)) as out_img:
                self.assertEqual(out_img.format, "JPEG")
                self.assertLessEqual(max(out_img.size), 1024)

    def test_long_text_post_skips_vision(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_dir = Path(tmpdir) / "media"
            media_dir.mkdir()
            _make_image_file(media_dir / "long.jpg", size=(400, 400), fmt="JPEG")

            long_text = "Подробный разбор матча " * 12
            raw = f'<img src="/media/long.jpg" />\n{long_text}'
            result = extract_short_post_image(
                raw_content=raw,
                cleaned_content=long_text,
                media_dir=media_dir,
            )
            self.assertIsNone(result)

    def test_video_post_thumbnail_skips_vision(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_dir = Path(tmpdir) / "media"
            media_dir.mkdir()
            _make_image_file(media_dir / "clip_thumb.jpg", size=(400, 400), fmt="JPEG")

            raw = (
                '<video src="/media/clip.mp4" poster="/media/clip_thumb.jpg"></video>\n'
                '<img src="/media/clip_thumb.jpg" />\n'
                "FUT чемпионы мейджора, кстати."
            )
            result = extract_short_post_image(
                raw_content=raw,
                cleaned_content="FUT чемпионы мейджора, кстати.",
                media_dir=media_dir,
            )
            self.assertIsNone(result)

    def test_blocks_path_traversal_and_remote_urls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            media_dir = base / "media"
            media_dir.mkdir()
            _make_image_file(base / "secret.jpg", size=(100, 100), fmt="JPEG")

            traversal_raw = '<img src="/media/../secret.jpg" />\nКороткий пост'
            self.assertIsNone(
                extract_short_post_image(traversal_raw, "Короткий пост", media_dir=media_dir)
            )

            remote_raw = '<img src="https://evil.example/img.jpg" />\nКороткий пост'
            self.assertIsNone(
                extract_short_post_image(remote_raw, "Короткий пост", media_dir=media_dir)
            )

            bad_ext = media_dir / "vector.svg"
            bad_ext.write_text("<svg></svg>", encoding="utf-8")
            svg_raw = '<img src="/media/vector.svg" />\nКороткий пост'
            self.assertIsNone(
                extract_short_post_image(svg_raw, "Короткий пост", media_dir=media_dir)
            )


class TestGeminiClientVisionPayload(unittest.IsolatedAsyncioTestCase):
    async def test_analyze_article_attaches_inline_image_and_parses_usage(self):
        captured: dict = {}

        class _FakeResponse:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": (
                                            '{"russian_title": "NAVI обыграли FUT на карте Ancient (13:10)",'
                                            ' "short_summary": "Шуточный пост после победы NAVI на одной карте Ancient (13:10).",'
                                            ' "why_it_matters": "Это лишь первая карта матча, а не финал турнира.",'
                                            ' "key_points": ["Ancient 13:10"],'
                                            ' "importance_score": 3.5,'
                                            ' "category": "CS2"}'
                                        )
                                    }
                                ]
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 1850,
                        "candidatesTokenCount": 92,
                    },
                }

        class _FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def post(self, url, json=None, headers=None):
                captured["url"] = url
                captured["payload"] = json
                captured["headers"] = headers
                return _FakeResponse()

        client = GeminiClient(api_key="test-key", model="gemini-3.5-flash-lite", base_url="https://example.test/v1beta")
        img_bytes = b"\xff\xd8\xff\xe0fakejpeg"

        with patch("app.ai.client.httpx.AsyncClient", _FakeAsyncClient):
            res = await client.analyze_article(
                title="NAVI — ЧЕМПИОНЫ PGL SINGAPORE 2026",
                text="NAVI — ЧЕМПИОНЫ PGL SINGAPORE 2026",
                source_name="Telegram: @newcsgo",
                image_data=("image/jpeg", img_bytes),
            )

        self.assertIsNotNone(res)
        self.assertEqual(res.importance_score, 3.5)
        self.assertEqual(res.prompt_tokens, 1850)
        self.assertEqual(res.completion_tokens, 92)
        parts = captured["payload"]["contents"][0]["parts"]
        self.assertEqual(len(parts), 2)
        self.assertIn("inline_data", parts[1])
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/jpeg")
        self.assertEqual(parts[1]["inline_data"]["data"], base64.b64encode(img_bytes).decode("ascii"))
        self.assertEqual(captured["headers"]["x-goog-api-key"], "test-key")


class TestSummarizerVisionTitleCorrection(unittest.IsolatedAsyncioTestCase):
    async def test_clickbait_post_title_is_corrected_while_preserving_importance_boost(self):
        article = SimpleNamespace(
            id=70727,
            title="NAVI — ЧЕМПИОНЫ MAJOR SINGAPORE 2026",
            raw_content='<img src="/media/tg_newcsgo_109989.jpg" />\nNAVI — ЧЕМПИОНЫ MAJOR SINGAPORE 2026',
            cleaned_content="NAVI — ЧЕМПИОНЫ MAJOR SINGAPORE 2026",
            published_at=datetime.now(timezone.utc),
            status=ArticleStatus.PROCESSED,
            importance_score=None,
            category_id=None,
            summary=None,
            source=SimpleNamespace(name="Telegram: @newcsgo", url="https://t.me/newcsgo"),
        )
        category = SimpleNamespace(id=5, name="CS2", slug="cs2")

        cand_res = MagicMock()
        cand_res.scalars.return_value.all.return_value = [article]
        recent_res = MagicMock()
        recent_res.scalars.return_value.all.return_value = []
        sum_res = MagicMock()
        sum_res.scalar_one_or_none.return_value = None

        session = MagicMock()
        session.execute = AsyncMock(side_effect=[cand_res, recent_res, sum_res])
        session.add = MagicMock()
        session.commit = AsyncMock()
        session.rollback = AsyncMock()

        fake_ai = MagicMock()
        fake_ai.model = "mock-model"
        fake_ai.analyze_article = AsyncMock(
            return_value=ArticleAnalysisResult(
                russian_title="NAVI обыграли FUT на карте Ancient (13:10) на PGL Major Singapore",
                short_summary="Шуточный пост после победы NAVI над FUT на одной карте Ancient со счётом 13:10.",
                why_it_matters="Победа на одной карте четвертьфинала, а не чемпионство на турнире.",
                key_points=["NAVI 13:10 FUT на Ancient"],
                importance_score=7.5,
                category="CS2",
                prompt_tokens=1900,
                completion_tokens=85,
            )
        )

        service = SummarizerService(session=session, ai_client=fake_ai)
        service.get_or_create_category = AsyncMock(return_value=category)

        with patch("app.services.summarizer.extract_short_post_image", return_value=("image/jpeg", b"jpg")):
            count = await service.summarize_pending_articles(limit=5)

        self.assertEqual(count, 1)
        # Importance boost is preserved as before (not filtered out for clickbait)
        self.assertGreaterEqual(article.importance_score, 8.5)
        # Clickbait Russian title must be replaced by factual Vision title
        self.assertEqual(article.title, "NAVI обыграли FUT на карте Ancient (13:10) на PGL Major Singapore")
        self.assertEqual(article.status, ArticleStatus.SUMMARIZED)
        # Summary record must store token counts
        added_summary = session.add.call_args[0][0]
        self.assertEqual(added_summary.prompt_tokens, 1900)
        self.assertEqual(added_summary.completion_tokens, 85)


if __name__ == "__main__":
    unittest.main()
