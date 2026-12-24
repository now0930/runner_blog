from telethon import TelegramClient
import logging
import os

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}


def get_document_filename(document):
    """Safely extract a filename from a Telethon document's attributes."""
    if not document or isinstance(document, bool):
        return None
    for attr in getattr(document, 'attributes', None) or []:
        file_name = getattr(attr, 'file_name', None)
        if file_name:
            return os.path.basename(file_name)
    return None


class TelegramManager:
    def __init__(self, config):
        self.config = config

        self.client = TelegramClient(
            self.config.TELEGRAM_SESSION_FILE,
            self.config.API_ID,
            self.config.API_HASH
        )
        self.target_chat_id = int(self.config.CHAT_ID)  # Ensure it's an integer

    async def connect(self):
        # 1. Establish connection to Telegram servers
        await self.client.connect()

        # 2. Check if the session is already authorized
        if await self.client.is_user_authorized():
            logger.info("Telegram client connected and already authorized.")
        else:
            # 3. Only start the auth flow if not authorized
            logger.info("Telegram client not authorized. Starting auth flow...")
            await self.client.start(phone=self.config.PHONE_NUMBER)
            logger.info("Telegram client authorized successfully.")

    def is_gpx_message(self, message):
        document = getattr(message, 'document', None)
        if not document or isinstance(document, bool):
            return False
        mime_type = (getattr(document, 'mime_type', '') or '').lower()
        file_name = get_document_filename(document)
        if mime_type in ('application/gpx+xml', 'application/xml', 'text/xml'):
            return True
        return bool(file_name and file_name.lower().endswith('.gpx'))

    def is_image_message(self, message):
        media = getattr(message, 'media', None)
        if media is not None and getattr(media, 'webpage', None) is not None:
            return False
        if getattr(message, 'photo', None):
            return True
        document = getattr(message, 'document', None)
        if not document or isinstance(document, bool):
            return False
        mime_type = (getattr(document, 'mime_type', '') or '').lower()
        if mime_type.startswith('image/'):
            return True
        file_name = get_document_filename(document)
        if file_name and os.path.splitext(file_name)[1].lower() in IMAGE_EXTENSIONS:
            return True
        return False

    async def download_gpx_file(self, message):
        document = getattr(message, 'document', None)
        if not document:
            logger.warning("No document found in message.")
            return None

        file_name = get_document_filename(document)
        mime_type = (getattr(document, 'mime_type', '') or '').lower()

        # Check if it's a GPX file
        if mime_type not in ('application/gpx+xml', 'application/xml', 'text/xml') and not (
            file_name and file_name.lower().endswith('.gpx')
        ):
            logger.warning(f"Skipping non-GPX file: {file_name or mime_type}")
            return None

        if not file_name:
            msg_id = getattr(message, 'id', 'unknown')
            file_name = f"activity_{msg_id}.gpx"

        file_path = os.path.join(self.config.DOWNLOADS_DIR, file_name)

        try:
            logger.info(f"Downloading {file_name} to {self.config.DOWNLOADS_DIR}.")
            downloaded = await message.download_media(file=file_path)
            result_path = downloaded or file_path
            logger.info(f"Successfully downloaded {file_name}.")
            return result_path
        except Exception as e:
            logger.error(f"Failed to download file {file_name}: {e}")
            return None

    async def download_image_file(self, message):
        if not self.is_image_message(message):
            logger.warning("No image found in message.")
            return None

        msg_id = getattr(message, 'id', None)
        prefix = f"tg_img_{msg_id}" if msg_id is not None else "tg_img"
        document = getattr(message, 'document', None)
        file_name = get_document_filename(document)

        if file_name:
            target_path = os.path.join(self.config.DOWNLOADS_DIR, f"{prefix}_{file_name}")
        else:
            # Leave extension off so Telethon appends the actual image extension (e.g., .jpg)
            target_path = os.path.join(self.config.DOWNLOADS_DIR, prefix)

        try:
            logger.info(f"Downloading image from message {msg_id} to {self.config.DOWNLOADS_DIR}.")
            downloaded = await message.download_media(file=target_path)
            if not downloaded:
                logger.warning(f"Image download returned no path for message {msg_id}.")
                return None
            logger.info(f"Successfully downloaded image: {downloaded}")
            return downloaded
        except Exception as e:
            logger.error(f"Failed to download image from message {msg_id}: {e}")
            return None
