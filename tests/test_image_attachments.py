import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from gemini_support import AnalysisError
import main
from media_bundle import SubmissionCoordinator
from report import render_report
from telegram_bot import TelegramManager
from wordpress import WordPressPublisher


def _make_telegram_manager(downloads_dir):
    config = SimpleNamespace(
        TELEGRAM_SESSION_FILE=os.path.join(downloads_dir, "test.session"),
        API_ID="12345",
        API_HASH="hash",
        CHAT_ID="12345",
        DOWNLOADS_DIR=downloads_dir,
    )
    with patch("telegram_bot.TelegramClient"):
        return TelegramManager(config)


class TelegramImageDetectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_detects_photo_and_image_document_and_ignores_webpage_preview(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = _make_telegram_manager(tmpdir)

            photo_msg = SimpleNamespace(id=1, photo=object(), document=None, media=SimpleNamespace())
            self.assertTrue(mgr.is_image_message(photo_msg))

            doc_img_msg = SimpleNamespace(
                id=2,
                photo=None,
                media=None,
                document=SimpleNamespace(
                    mime_type="image/png",
                    attributes=[
                        SimpleNamespace(w=1000, h=800),  # DocumentAttributeImageSize first
                        SimpleNamespace(file_name="한강.png"),
                    ],
                ),
            )
            self.assertTrue(mgr.is_image_message(doc_img_msg))

            webpage_msg = SimpleNamespace(
                id=3,
                photo=object(),
                document=None,
                media=SimpleNamespace(webpage=object()),
            )
            self.assertFalse(mgr.is_image_message(webpage_msg))

            pdf_msg = SimpleNamespace(
                id=4,
                photo=None,
                media=None,
                document=SimpleNamespace(
                    mime_type="application/pdf",
                    attributes=[SimpleNamespace(file_name="notes.pdf")],
                ),
            )
            self.assertFalse(mgr.is_image_message(pdf_msg))

    async def test_download_image_file_handles_photo_and_document(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = _make_telegram_manager(tmpdir)

            photo_msg = SimpleNamespace(
                id=10,
                photo=object(),
                document=None,
                media=None,
                download_media=AsyncMock(return_value=os.path.join(tmpdir, "tg_img_10.jpg")),
            )
            path = await mgr.download_image_file(photo_msg)
            self.assertEqual(path, os.path.join(tmpdir, "tg_img_10.jpg"))
            photo_msg.download_media.assert_awaited_once_with(file=os.path.join(tmpdir, "tg_img_10"))

            doc_msg = SimpleNamespace(
                id=11,
                photo=None,
                media=None,
                document=SimpleNamespace(
                    mime_type="image/jpeg",
                    attributes=[SimpleNamespace(file_name="sunset.jpg")],
                ),
                download_media=AsyncMock(return_value=os.path.join(tmpdir, "tg_img_11_sunset.jpg")),
            )
            doc_path = await mgr.download_image_file(doc_msg)
            self.assertEqual(doc_path, os.path.join(tmpdir, "tg_img_11_sunset.jpg"))
            doc_msg.download_media.assert_awaited_once_with(
                file=os.path.join(tmpdir, "tg_img_11_sunset.jpg")
            )


class WordPressImageUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_upload_media_uses_correct_mime_and_latin1_safe_headers(self):
        config = SimpleNamespace(
            WORDPRESS_URL="https://myblog.com",
            WORDPRESS_USERNAME="admin",
            WORDPRESS_PASSWORD="app-password",
        )
        wp = WordPressPublisher(config)

        with tempfile.TemporaryDirectory() as tmpdir:
            gpx_path = Path(tmpdir) / "run.gpx"
            gpx_path.write_text("<gpx/>", encoding="utf-8")

            img_path = Path(tmpdir) / "한강 러닝.jpg"
            img_path.write_bytes(b"\xff\xd8\xff\xe0test")

            png_path = Path(tmpdir) / "route.png"
            png_path.write_bytes(b"\x89PNGtest")

            with patch("requests.post") as mock_post:
                mock_post.return_value = Mock(
                    status_code=201,
                    json=Mock(return_value={"id": 501, "source_url": "https://myblog.com/uploads/img.jpg"}),
                )

                await wp.upload_media(str(gpx_path))
                gpx_call = mock_post.call_args
                self.assertEqual(gpx_call.kwargs["files"]["file"][2], "application/gpx+xml")

                media_id, url, source_url = await wp.upload_media(str(img_path))
                self.assertEqual(media_id, 501)
                self.assertEqual(source_url, "https://myblog.com/uploads/img.jpg")
                img_call = mock_post.call_args
                self.assertEqual(img_call.kwargs["files"]["file"][2], "image/jpeg")
                disposition = img_call.kwargs["headers"]["Content-Disposition"]
                # Must be strictly latin-1 encodable for requests/http.client
                disposition.encode("latin-1")
                self.assertIn("filename*=UTF-8''", disposition)
                self.assertTrue(img_call.kwargs["files"]["file"][0].endswith(".jpg"))

                await wp.upload_media(str(png_path))
                png_call = mock_post.call_args
                self.assertEqual(png_call.kwargs["files"]["file"][2], "image/png")


class ReportImageRenderingTests(unittest.TestCase):
    def test_images_rendered_below_route_map_with_escaping(self):
        stats = {"distance": 5000.0, "duration": 1500.0, "splits": []}
        analysis = {"summary": "좋은 러닝", "training": ["가볍게 회복"]}
        images = [
            {
                "url": "https://example.com/img1.jpg",
                "caption": "한강 <야경>",
                "alt": '야경 "사진"',
            },
            {
                "url": "https://example.com/img2.png",
                "caption": "",
                "alt": "러닝 사진 2",
            },
        ]
        html = render_report(stats, analysis, "run.gpx", images=images)
        route_pos = html.index("<h2>달린 경로</h2>")
        photos_pos = html.index("<h2>러닝 사진</h2>")
        self.assertGreater(photos_pos, route_pos)
        self.assertIn('src="https://example.com/img1.jpg"', html)
        self.assertIn('alt="야경 &quot;사진&quot;"', html)
        self.assertIn("<figcaption>한강 &lt;야경&gt;</figcaption>", html)
        self.assertIn('src="https://example.com/img2.png"', html)
        self.assertNotIn("<figcaption></figcaption>", html)

    def test_report_without_images_omits_photo_section(self):
        stats = {"distance": 5000.0, "duration": 1500.0, "splits": []}
        analysis = {"summary": "좋은 러닝", "training": ["가볍게 회복"]}
        html = render_report(stats, analysis, "run.gpx")
        self.assertNotIn("<h2>러닝 사진</h2>", html)


class ImageBundlingPipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        main.reset_submission_coordinator()

    def tearDown(self):
        main.reset_submission_coordinator()

    def _build_mocks(self, activity_type="running"):
        gpx_processor = Mock()
        gpx_processor.process.return_value = {
            "distance": 6000.0,
            "duration": 1800.0,
            "activity_type": activity_type,
            "gpx_file_path": "/tmp/run.gpx",
        }
        analyzer = Mock()
        analyzer.analyze_gpx_data.return_value = {
            "title": "6km 아침 러닝",
            "summary": "일정한 페이스로 완주했습니다.",
            "training": ["다음 러닝은 회복 주로 진행하세요."],
        }
        publisher = Mock()
        publisher.is_enabled = True
        publisher.copy_file_to_expected_location.return_value = True
        publisher.create_post.return_value = {"id": 777, "link": "https://example.com/777"}
        return gpx_processor, analyzer, publisher

    async def test_images_before_gpx_are_uploaded_appended_and_featured(self):
        gpx_processor, analyzer, publisher = self._build_mocks()
        publisher.upload_media = AsyncMock(
            side_effect=[
                (100, "https://example.com/gpx/run.gpx", "https://example.com/gpx/run.gpx"),
                (201, "https://example.com/img1.jpg", "https://example.com/img1.jpg"),
                (202, "https://example.com/img2.jpg", "https://example.com/img2.jpg"),
            ]
        )
        manager = SimpleNamespace(
            is_image_message=lambda m: bool(getattr(m, "photo", None)),
            download_image_file=AsyncMock(side_effect=["/tmp/p1.jpg", "/tmp/p2.jpg"]),
            download_gpx_file=AsyncMock(return_value="/tmp/run.gpx"),
        )
        config = SimpleNamespace(CHAT_ID="12345", GPX_IMAGE_WAIT_SECONDS=0, PENDING_IMAGE_TTL_SECONDS=600)

        with patch.multiple(
            main,
            _config=config,
            _telegram_manager=manager,
            _gpx_processor=gpx_processor,
            _analyzer=analyzer,
            _wordpress_publisher=publisher,
        ), patch("os.path.exists", return_value=True):
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=1, photo=object(), text="출발 전"))
            )
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=2, photo=object(), text=""))
            )
            await main.handle_new_message(
                SimpleNamespace(
                    message=SimpleNamespace(
                        chat_id=12345, id=3, photo=None, document=SimpleNamespace(mime_type="application/gpx+xml")
                    )
                )
            )

        publisher.create_post.assert_called_once()
        kwargs = publisher.create_post.call_args.kwargs
        self.assertEqual(kwargs["featured_media_id"], 201)
        content = kwargs["content"]
        self.assertLess(content.index("<h2>달린 경로</h2>"), content.index("<h2>러닝 사진</h2>"))
        self.assertLess(content.index("https://example.com/img1.jpg"), content.index("https://example.com/img2.jpg"))
        self.assertIn("<figcaption>출발 전</figcaption>", content)

    async def test_images_after_gpx_within_wait_window_and_grouped_order(self):
        gpx_processor, analyzer, publisher = self._build_mocks()
        publisher.upload_media = AsyncMock(
            side_effect=[
                (100, "https://example.com/gpx/run.gpx", "https://example.com/gpx/run.gpx"),
                (301, "https://example.com/first.jpg", "https://example.com/first.jpg"),
                (302, "https://example.com/second.jpg", "https://example.com/second.jpg"),
            ]
        )
        manager = SimpleNamespace(
            is_image_message=lambda m: bool(getattr(m, "photo", None)),
            download_image_file=AsyncMock(side_effect=["/tmp/second.jpg", "/tmp/first.jpg"]),
            download_gpx_file=AsyncMock(return_value="/tmp/run.gpx"),
        )
        config = SimpleNamespace(CHAT_ID="12345", GPX_IMAGE_WAIT_SECONDS=0.05, PENDING_IMAGE_TTL_SECONDS=600)

        with patch.multiple(
            main,
            _config=config,
            _telegram_manager=manager,
            _gpx_processor=gpx_processor,
            _analyzer=analyzer,
            _wordpress_publisher=publisher,
        ), patch("os.path.exists", return_value=True):
            # Send GPX first, then two images (out-of-order message_ids to verify ordering)
            await main.handle_new_message(
                SimpleNamespace(
                    message=SimpleNamespace(
                        chat_id=12345,
                        id=10,
                        grouped_id=999,
                        photo=None,
                        document=SimpleNamespace(mime_type="application/gpx+xml"),
                    )
                )
            )
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=12, grouped_id=999, photo=object()))
            )
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=11, grouped_id=999, photo=object()))
            )
            # Not published immediately while grace window is active
            publisher.create_post.assert_not_called()
            await asyncio.sleep(0.15)

        publisher.create_post.assert_called_once()
        kwargs = publisher.create_post.call_args.kwargs
        # message_id 11 was sorted before message_id 12 -> upload_media called in order (first.jpg -> 301)
        uploaded_paths = [call.args[0] for call in publisher.upload_media.call_args_list]
        self.assertEqual(uploaded_paths, ["/tmp/run.gpx", "/tmp/first.jpg", "/tmp/second.jpg"])
        self.assertEqual(kwargs["featured_media_id"], 301)

    async def test_walking_gpx_ignores_and_consumes_attached_images(self):
        gpx_processor, analyzer, publisher = self._build_mocks(activity_type="walking")
        publisher.upload_media = AsyncMock()
        manager = SimpleNamespace(
            is_image_message=lambda m: bool(getattr(m, "photo", None)),
            download_image_file=AsyncMock(return_value="/tmp/walk_photo.jpg"),
            download_gpx_file=AsyncMock(return_value="/tmp/walk.gpx"),
        )
        config = SimpleNamespace(CHAT_ID="12345", GPX_IMAGE_WAIT_SECONDS=0, PENDING_IMAGE_TTL_SECONDS=600)

        with patch.multiple(
            main,
            _config=config,
            _telegram_manager=manager,
            _gpx_processor=gpx_processor,
            _analyzer=analyzer,
            _wordpress_publisher=publisher,
        ):
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=1, photo=object()))
            )
            await main.handle_new_message(
                SimpleNamespace(
                    message=SimpleNamespace(
                        chat_id=12345, id=2, photo=None, document=SimpleNamespace(mime_type="application/gpx+xml")
                    )
                )
            )

        publisher.upload_media.assert_not_called()
        analyzer.analyze_gpx_data.assert_not_called()
        publisher.create_post.assert_called_once()
        kwargs = publisher.create_post.call_args.kwargs
        self.assertIsNone(kwargs["featured_media_id"])
        self.assertNotIn("img", kwargs["content"])
        # Ensure buffered image was consumed and won't leak into a later running GPX
        self.assertEqual(main._get_submission_coordinator()._pending_images, [])

    async def test_analysis_failure_skips_image_and_gpx_uploads(self):
        gpx_processor, analyzer, publisher = self._build_mocks()
        analyzer.analyze_gpx_data.side_effect = AnalysisError("API error")
        publisher.upload_media = AsyncMock()
        manager = SimpleNamespace(
            is_image_message=lambda m: bool(getattr(m, "photo", None)),
            download_image_file=AsyncMock(return_value="/tmp/p1.jpg"),
            download_gpx_file=AsyncMock(return_value="/tmp/run.gpx"),
        )
        config = SimpleNamespace(CHAT_ID="12345", GPX_IMAGE_WAIT_SECONDS=0, PENDING_IMAGE_TTL_SECONDS=600)

        with patch.multiple(
            main,
            _config=config,
            _telegram_manager=manager,
            _gpx_processor=gpx_processor,
            _analyzer=analyzer,
            _wordpress_publisher=publisher,
        ):
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=1, photo=object()))
            )
            await main.handle_new_message(
                SimpleNamespace(
                    message=SimpleNamespace(
                        chat_id=12345, id=2, photo=None, document=SimpleNamespace(mime_type="application/gpx+xml")
                    )
                )
            )

        publisher.upload_media.assert_not_called()
        publisher.create_post.assert_not_called()

    async def test_partial_image_upload_failure_still_publishes_succeeded_image(self):
        gpx_processor, analyzer, publisher = self._build_mocks()
        publisher.upload_media = AsyncMock(
            side_effect=[
                (100, "https://example.com/gpx/run.gpx", "https://example.com/gpx/run.gpx"),
                (None, None, None),
                (205, "https://example.com/ok.jpg", "https://example.com/ok.jpg"),
            ]
        )
        manager = SimpleNamespace(
            is_image_message=lambda m: bool(getattr(m, "photo", None)),
            download_image_file=AsyncMock(side_effect=["/tmp/bad.jpg", "/tmp/ok.jpg"]),
            download_gpx_file=AsyncMock(return_value="/tmp/run.gpx"),
        )
        config = SimpleNamespace(CHAT_ID="12345", GPX_IMAGE_WAIT_SECONDS=0, PENDING_IMAGE_TTL_SECONDS=600)

        with patch.multiple(
            main,
            _config=config,
            _telegram_manager=manager,
            _gpx_processor=gpx_processor,
            _analyzer=analyzer,
            _wordpress_publisher=publisher,
        ), patch("os.path.exists", return_value=True):
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=1, photo=object()))
            )
            await main.handle_new_message(
                SimpleNamespace(message=SimpleNamespace(chat_id=12345, id=2, photo=object()))
            )
            await main.handle_new_message(
                SimpleNamespace(
                    message=SimpleNamespace(
                        chat_id=12345, id=3, photo=None, document=SimpleNamespace(mime_type="application/gpx+xml")
                    )
                )
            )

        publisher.create_post.assert_called_once()
        kwargs = publisher.create_post.call_args.kwargs
        self.assertEqual(kwargs["featured_media_id"], 205)
        self.assertIn("https://example.com/ok.jpg", kwargs["content"])

    async def test_expired_pending_image_is_not_attached_and_second_gpx_flushes_first(self):
        now = [100.0]
        processed = []

        async def callback(gpx_path, images):
            processed.append((gpx_path, [img.path for img in images]))

        coordinator = SubmissionCoordinator(
            process_callback=callback,
            wait_seconds=0.05,
            image_ttl_seconds=10.0,
            clock=lambda: now[0],
        )

        # Old image expires before GPX arrives
        coordinator.add_image("/tmp/stale.jpg", message_id=1)
        now[0] = 120.0
        await coordinator.add_gpx("/tmp/run1.gpx", message_id=2)
        # Attach a fresh image to run1, then immediately send run2
        coordinator.add_image("/tmp/fresh1.jpg", message_id=3)
        await coordinator.add_gpx("/tmp/run2.gpx", message_id=4)
        coordinator.add_image("/tmp/fresh2.jpg", message_id=5)
        await coordinator.flush()

        self.assertEqual(
            processed,
            [
                ("/tmp/run1.gpx", ["/tmp/fresh1.jpg"]),
                ("/tmp/run2.gpx", ["/tmp/fresh2.jpg"]),
            ],
        )


if __name__ == "__main__":
    unittest.main()
