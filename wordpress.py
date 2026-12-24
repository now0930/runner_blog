import mimetypes
import requests
import logging
import os
import re
from html import unescape
from urllib.parse import quote, urlparse

logger = logging.getLogger(__name__)

class WordPressPublisher:
    def __init__(self, config):
        self.config = config
        
        # Debug: Check each WordPress credential individually
        self.is_enabled = True
        self.base_url = self.config.WORDPRESS_URL
        self.username = self.config.WORDPRESS_USERNAME
        self.password = self.config.WORDPRESS_PASSWORD
        
        # Safely construct API URLs with rstrip to handle trailing slashes
        if self.base_url:
            self.posts_api_url = f"{self.base_url.rstrip('/')}/wp-json/wp/v2/posts"
            self.media_api_url = f"{self.base_url.rstrip('/')}/wp-json/wp/v2/media"
            self.tags_api_url = f"{self.base_url.rstrip('/')}/wp-json/wp/v2/tags"
        else:
            self.posts_api_url = None
            self.media_api_url = None
            self.tags_api_url = None

        # Debug logging for WordPressPublisher initialization
        if not self.config.WORDPRESS_URL:
            logger.error("WordPressPublisher: WORDPRESS_URL is None or empty.")
            self.is_enabled = False
        elif not self.config.WORDPRESS_USERNAME:
            logger.error("WordPressPublisher: WORDPRESS_USERNAME is None or empty.")
            self.is_enabled = False
        elif not self.config.WORDPRESS_PASSWORD:
            logger.error("WordPressPublisher: WORDPRESS_PASSWORD is None or empty.")
            self.is_enabled = False
        else:
            logger.info(f"WordPressPublisher initialized successfully. Base URL: {self.base_url}")

        if not self.is_enabled:
            logger.warning("WordPress publishing is disabled due to missing credentials.")
            return
        
        logger.info("WordPressPublisher is enabled and ready.")

    def _get_auth_headers(self):
        # For WordPress REST API with basic auth, use a tuple for requests
        return (self.username, self.password)

    def get_relative_path(self, media_url):
        """Extracts wp-content/uploads/... path from full URL."""
        parsed = urlparse(media_url)
        path = parsed.path.lstrip('/')
        if 'wp-content/uploads' in path:
            return path[path.find('wp-content/uploads'):]
        return path

    def get_gpx_shortcode_path(self, file_path):
        """
        Converts a local file path to a WordPress relative path for the [sgpx] shortcode.
        """
        file_name = os.path.basename(file_path)
        return f"/wp-content/uploads/gpx/{file_name}"

    def get_gpx_shortcode_url(self, media_url):
        """
        Extracts the full URL from the media upload response for the [sgpx] shortcode.
        """
        if media_url:
            return media_url
        return None

    @staticmethod
    def _guess_mime_type(file_path):
        ext = os.path.splitext(file_path)[1].lower()
        explicit = {
            '.gpx': 'application/gpx+xml',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.png': 'image/png',
            '.webp': 'image/webp',
            '.gif': 'image/gif',
        }
        if ext in explicit:
            return explicit[ext]
        guessed, _ = mimetypes.guess_type(file_path)
        return guessed or 'application/octet-stream'

    @staticmethod
    def _build_upload_filename_and_disposition(file_name):
        safe_name = os.path.basename(file_name).replace('"', '').replace('\r', '').replace('\n', '')
        stem, ext = os.path.splitext(safe_name)
        ascii_stem = re.sub(r'[^A-Za-z0-9._-]', '_', stem).strip('._')
        ascii_ext = re.sub(r'[^A-Za-z0-9.]', '', ext)
        ascii_name = f"{ascii_stem or 'upload'}{ascii_ext}"
        try:
            safe_name.encode('ascii')
            is_ascii = True
        except UnicodeEncodeError:
            is_ascii = False
        if is_ascii and safe_name:
            return safe_name, f'attachment; filename="{safe_name}"'
        encoded = quote(safe_name)
        return ascii_name, f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}'

    async def upload_media(self, file_path, mime_type=None):
        """
        Uploads a file (GPX or image) to WordPress media library and returns its ID and URL.
        Returns: (media_id, media_url, source_url)
        """
        if not self.is_enabled:
            logger.warning("WordPress publisher is not enabled. Cannot upload media.")
            return None, None, None

        file_name = os.path.basename(file_path)
        content_type = mime_type or self._guess_mime_type(file_path)
        upload_name, disposition = self._build_upload_filename_and_disposition(file_name)
        try:
            with open(file_path, 'rb') as f:
                files = {'file': (upload_name, f, content_type)}
                headers = {
                    'Content-Disposition': disposition
                }

                logger.info(f"Uploading {file_name} ({content_type}) to WordPress media library...")
                response = requests.post(
                    self.media_api_url,
                    auth=self._get_auth_headers(),
                    files=files,
                    headers=headers,
                    timeout=60
                )
                if response.status_code not in (200, 201):
                    logger.error(f"WordPress media upload failed with status {response.status_code}: {response.text}")
                    return None, None, None

                media_data = response.json()
                media_id = media_data.get('id')
                media_url = media_data.get('source_url')
                source_url = media_data.get('source_url')
                logger.info(f"Successfully uploaded media. ID: {media_id}, URL: {media_url}")
                return media_id, media_url, source_url
        except FileNotFoundError:
            logger.error(f"Media file not found at {file_path}")
            return None, None, None
        except requests.exceptions.RequestException as e:
            logger.error(f"Error uploading media to WordPress: {e}")
            return None, None, None
        except Exception as e:
            logger.error(f"An unexpected error occurred during media upload: {e}")
            return None, None, None

    def copy_file_to_expected_location(self, source_path, target_path):
        """
        Copies the uploaded file to the expected location if it doesn't exist there.
        Adjusts permissions if needed.
        """
        try:
            if not os.path.exists(target_path):
                logger.info(f"Copying file from {source_path} to {target_path}")
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                with open(source_path, 'rb') as src:
                    with open(target_path, 'wb') as dst:
                        dst.write(src.read())
                
                # Adjust permissions (readable by web server)
                try:
                    os.chmod(target_path, 0o644)
                except OSError as perm_err:
                    logger.warning(f"Could not change permissions for {target_path}: {perm_err}")
                logger.info(f"File copied: {target_path}")
                return True
            else:
                logger.info(f"File already exists at {target_path}")
                return True
        except Exception as e:
            logger.error(f"Failed to copy file to expected location: {e}")
            return False

    def _get_or_create_tag_id(self, name):
        """Find an existing WordPress tag by exact name, or create it if absent."""
        cleaned = name.strip()
        if not cleaned or not self.tags_api_url:
            return None

        target = cleaned.lower()
        try:
            response = requests.get(
                self.tags_api_url,
                auth=self._get_auth_headers(),
                params={'search': cleaned, 'per_page': 100},
                timeout=15
            )
            if response.status_code != 200:
                logger.error(
                    "WordPress tag lookup failed for '%s' (Status %s): %s",
                    cleaned, response.status_code, response.text
                )
                return None

            for item in response.json():
                item_name = unescape(str(item.get('name', ''))).strip().lower()
                if item_name == target and item.get('id') is not None:
                    return int(item['id'])

            create_response = requests.post(
                self.tags_api_url,
                auth=self._get_auth_headers(),
                json={'name': cleaned},
                timeout=15
            )
            if create_response.status_code in (200, 201):
                tag_id = create_response.json().get('id')
                if tag_id is not None:
                    logger.info("Created WordPress tag '%s' (ID: %s)", cleaned, tag_id)
                    return int(tag_id)
            elif create_response.status_code == 400:
                error_data = create_response.json()
                if error_data.get('code') == 'term_exists':
                    term_id = (error_data.get('data') or {}).get('term_id')
                    if term_id is not None:
                        return int(term_id)

            logger.error(
                "WordPress tag creation failed for '%s' (Status %s): %s",
                cleaned, create_response.status_code, create_response.text
            )
            return None
        except (requests.exceptions.RequestException, ValueError, TypeError) as e:
            logger.error("Error resolving WordPress tag '%s': %s", cleaned, e)
            return None

    def resolve_tag_ids(self, tags):
        """Convert a sequence of tag IDs or tag names into unique WordPress tag IDs."""
        if not self.is_enabled or not tags:
            return []

        resolved = []
        seen_names = set()
        for tag in tags:
            tag_id = None
            if isinstance(tag, int) and not isinstance(tag, bool):
                tag_id = tag
            elif isinstance(tag, str):
                cleaned = tag.strip()
                if not cleaned or cleaned.lower() in seen_names:
                    continue
                seen_names.add(cleaned.lower())
                tag_id = self._get_or_create_tag_id(cleaned)
            if tag_id is not None and tag_id not in resolved:
                resolved.append(tag_id)
        return resolved

    def create_post(self, title, content, status='publish', featured_media_id=None, tags=None):
        """
        Creates a new post on WordPress, optionally associating featured media and tags.
        Note: Non-image media (like GPX) must NOT be passed to featured_media_id.
        """
        if not self.is_enabled:
            logger.warning("WordPress publisher is not enabled. Cannot create post.")
            return None

        payload = {
            'title': title,
            'content': content,
            'status': status,
            "categories": [1792]
        }
        if featured_media_id:
            payload['featured_media'] = featured_media_id
        if tags:
            tag_ids = self.resolve_tag_ids(tags)
            if tag_ids:
                payload['tags'] = tag_ids

        try:
            logger.info(f"Creating WordPress post: '{title}'")
            response = requests.post(
                self.posts_api_url,
                auth=self._get_auth_headers(),
                json=payload,
                timeout=30
            )
            
            if response.status_code != 201:
                logger.error(f"WordPress post creation failed (Status {response.status_code}): {response.text}")
                return None
            
            post_data = response.json()
            logger.info(f"Successfully created WordPress post ID {post_data.get('id')}: {post_data.get('link', 'N/A')}")
            return post_data
        except requests.exceptions.RequestException as e:
            logger.error(f"Error creating WordPress post: {e}")
            return None
        except Exception as e:
            logger.error(f"An unexpected error occurred during post creation: {e}")
            return None
