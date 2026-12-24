import asyncio
import logging
import os
import time
from telethon import events
from config import ConfigManager
from analyzer import create_analyzer
from gemini_support import AnalysisError
from media_bundle import SubmissionCoordinator, cleanup_files
from processor import GpxProcessor
from report import build_post_tags, render_report, render_walking_report
from telegram_bot import TelegramManager
from wordpress import WordPressPublisher

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Global instances (for simplicity in event handler access)
# These will be initialized in main() and passed implicitly or accessed via closure.
_config = None
_telegram_manager = None
_gpx_processor = None
_wordpress_publisher = None
_target_chat = None
_analyzer = None
_submission_coordinator = None


def _get_submission_coordinator():
    global _submission_coordinator
    wait_seconds = float(getattr(_config, "GPX_IMAGE_WAIT_SECONDS", 0))
    ttl_seconds = float(getattr(_config, "PENDING_IMAGE_TTL_SECONDS", 600))
    if _submission_coordinator is None:
        _submission_coordinator = SubmissionCoordinator(
            process_callback=process_gpx_submission,
            wait_seconds=wait_seconds,
            image_ttl_seconds=ttl_seconds,
        )
    else:
        _submission_coordinator.configure(
            wait_seconds=wait_seconds,
            image_ttl_seconds=ttl_seconds,
        )
    return _submission_coordinator


def reset_submission_coordinator():
    global _submission_coordinator
    if _submission_coordinator is not None:
        _submission_coordinator.reset()
    _submission_coordinator = None


def _extract_caption(message):
    for attr in ("raw_text", "message", "text"):
        value = getattr(message, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _is_image_message(manager, message):
    checker = getattr(manager, "is_image_message", None)
    if callable(checker):
        return checker(message)
    media = getattr(message, "media", None)
    if media is not None and getattr(media, "webpage", None) is not None:
        return False
    return bool(getattr(message, "photo", None))


async def process_gpx_submission(gpx_file_path, attached_images=None):
    attached_images = list(attached_images or [])
    image_paths = [img.path for img in attached_images]

    # Process GPX
    gpx_stats = _gpx_processor.process(gpx_file_path)

    if not gpx_stats:
        logger.warning("Failed to process GPX stats.")
        return

    logger.info(f"GPX stats processed: {gpx_stats}")

    if gpx_stats.get('activity_type') == 'walking':
        if attached_images:
            logger.info(
                "Walking GPX detected; skipping %d attached image(s) per walking post policy.",
                len(attached_images),
            )
            cleanup_files(image_paths)
        if not gpx_stats.get('distance') or not gpx_stats.get('duration'):
            logger.error("Walking GPX lacks distance or duration; publication skipped: %s", gpx_file_path)
            return
        title, content = render_walking_report(gpx_stats)
        tags = build_post_tags(gpx_stats)
        if _wordpress_publisher and _wordpress_publisher.is_enabled:
            post_data = _wordpress_publisher.create_post(
                title=title, content=content, status='publish',
                featured_media_id=None, tags=tags)
            if post_data:
                logger.info("Published walking post: %s", post_data.get('id'))
            else:
                logger.error("Failed to publish walking GPX: %s", gpx_file_path)
        else:
            logger.warning("WordPress publisher not enabled, skipping walking post.")
        return

    # Analyze with analyzer (using factory-created instance)
    if not _analyzer:
        logger.warning("No analyzer available. Skipping analysis.")
        return

    try:
        analysis = _analyzer.analyze_gpx_data(gpx_stats)
    except AnalysisError as error:
        logger.error("Analysis failed; GPX retained at %s; publication skipped: %s",
                     gpx_file_path, error)
        return
    except Exception as ex:
        logger.exception("Unexpected error during analysis: %s", ex)
        return

    if not analysis:
        logger.warning("Analyzer failed or returned no data.")
        return

    logger.info(f"Analyzer completed. Title: {analysis.get('title')}")

    file_name = os.path.basename(gpx_file_path)
    post_title = analysis.get('title', f"GPX Activity: {file_name}")

    # Upload GPX to WordPress Media Library
    if _wordpress_publisher and _wordpress_publisher.is_enabled:
        await _wordpress_publisher.upload_media(gpx_file_path)
    else:
        logger.warning("WordPress publisher not enabled, skipping media upload.")

    # Copy file to expected local path to avoid WP media library renaming issues
    # Target path: /var/www/html/wordpress/wp-content/uploads/gpx/{filename}
    target_path = f"/var/www/html/wordpress/wp-content/uploads/gpx/{file_name}"

    if _wordpress_publisher and _wordpress_publisher.is_enabled:
        _wordpress_publisher.copy_file_to_expected_location(gpx_file_path, target_path)

        # 파일 생성 확인 대기 루프
        for _ in range(3):
            if os.path.exists(target_path):
                logger.info("File confirmed on disk.")
                break
            time.sleep(1)
        else:
            logger.warning("File check timed out, proceeding anyway.")

    # Upload attached images to WordPress Media Library (running posts only)
    uploaded_images = []
    featured_media_id = None
    if attached_images and _wordpress_publisher and _wordpress_publisher.is_enabled:
        total_images = len(attached_images)
        for index, image in enumerate(attached_images, start=1):
            img_id, img_url, img_source_url = await _wordpress_publisher.upload_media(image.path)
            final_url = img_source_url or img_url
            if img_id and final_url:
                if featured_media_id is None:
                    featured_media_id = img_id
                default_alt = post_title if total_images == 1 else f"{post_title} ({index})"
                uploaded_images.append({
                    "url": final_url,
                    "caption": image.caption,
                    "alt": image.caption or default_alt,
                })
            else:
                logger.warning("Failed to upload attached image to WordPress: %s", image.path)

    # Prepare content for WordPress post
    post_content = render_report(gpx_stats, analysis, file_name, images=uploaded_images)
    post_tags = build_post_tags(gpx_stats)

    # Create WordPress post (only an uploaded image ID is ever passed as featured_media_id)
    if _wordpress_publisher and _wordpress_publisher.is_enabled:
        post_data = _wordpress_publisher.create_post(
            title=post_title,
            content=post_content,
            status='publish',
            featured_media_id=featured_media_id,
            tags=post_tags
        )

        if post_data:
            logger.info(f"Successfully published post: {post_data.get('id')}")
            cleanup_files(image_paths)
        else:
            logger.error(f"Failed to create WordPress post for {file_name}. Check WordPress API logs.")
    else:
        logger.warning("WordPress publisher not enabled, skipping post creation.")


# Event handler for new messages
async def handle_new_message(event):
    message = event.message
    # 모든 메시지를 받되, 우리가 원하는 CHAT_ID 가 아니면 즉시 무시
    if message.chat_id != int(_config.CHAT_ID):
        return

    coordinator = _get_submission_coordinator()
    msg_id = getattr(message, "id", None)
    grouped_id = getattr(message, "grouped_id", None)

    if _is_image_message(_telegram_manager, message):
        downloader = getattr(_telegram_manager, "download_image_file", None)
        if not callable(downloader):
            logger.warning("Image downloader not available; skipping image message.")
            return
        logger.info(f"Receiving image from target chat: {message.chat_id}")
        image_path = await downloader(message)
        if image_path:
            coordinator.add_image(
                path=image_path,
                message_id=msg_id,
                grouped_id=grouped_id,
                caption=_extract_caption(message),
            )
        else:
            logger.warning("Failed to download image file.")
        return

    if not getattr(message, "document", None):
        return

    logger.info(f"Processing GPX from target chat: {message.chat_id}")

    gpx_file_path = await _telegram_manager.download_gpx_file(message)

    if gpx_file_path:
        logger.info(f"GPX file downloaded to: {gpx_file_path}")
        await coordinator.add_gpx(
            gpx_file_path=gpx_file_path,
            message_id=msg_id,
            grouped_id=grouped_id,
        )
    else:
        logger.warning("Failed to download GPX file.")


async def main():
    global _config, _telegram_manager, _gpx_processor, _analyzer, _wordpress_publisher, _target_chat
    global _submission_coordinator

    _config = ConfigManager()

    _telegram_manager = TelegramManager(_config)
    _gpx_processor = GpxProcessor()
    _analyzer = create_analyzer(_config)
    _wordpress_publisher = WordPressPublisher(_config)
    _submission_coordinator = SubmissionCoordinator(
        process_callback=process_gpx_submission,
        wait_seconds=_config.GPX_IMAGE_WAIT_SECONDS,
        image_ttl_seconds=_config.PENDING_IMAGE_TTL_SECONDS,
    )

    await _telegram_manager.connect()

    # Force cache dialogs immediately after connection to ensure server-side chat info is available
    await _telegram_manager.client.get_dialogs()

    # Fetch the chat entity immediately after client is connected
    try:
        chat_id_str = int(_config.CHAT_ID)
        target_chat = await _telegram_manager.client.get_entity(chat_id_str)
        logger.info(f"Successfully fetched chat entity: {target_chat.title} (ID: {target_chat.id})")
        _target_chat = target_chat
    except Exception as e:
        logger.error(f"Error fetching chat entity: {e}. Please ensure the chat ID is correct and accessible.")
        logger.critical("Cannot start bot without valid chat entity. Exiting.")
        return  # Exit if the chat entity cannot be found.

    # Register the event handler without chats parameter to avoid ValueError
    _telegram_manager.client.add_event_handler(
        handle_new_message,
        events.NewMessage()
    )

    logger.info(f"Bot started. Listening for GPX files and images in chat ID: {_config.CHAT_ID}")

    # Keep the client running to listen for events
    try:
        await _telegram_manager.client.run_until_disconnected()
    finally:
        if _submission_coordinator is not None:
            await _submission_coordinator.flush()
    logger.info("Bot disconnected.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped manually.")
    except Exception as e:
        logger.critical(f"An unhandled critical error occurred: {e}", exc_info=True)
