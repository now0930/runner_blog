"""Coordinate bundling Telegram images with GPX uploads across send patterns."""
import asyncio
from dataclasses import dataclass, field
import logging
import os
import time

logger = logging.getLogger(__name__)


def cleanup_files(paths):
    """Best-effort removal of temporary downloaded image files."""
    for path in paths or []:
        if not path:
            continue
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as exc:
            logger.debug("Could not remove temporary file %s: %s", path, exc)


@dataclass
class PendingImage:
    path: str
    received_at: float
    message_id: int | None = None
    grouped_id: int | None = None
    caption: str = ""


@dataclass
class GpxBatch:
    gpx_file_path: str
    received_at: float
    message_id: int | None = None
    grouped_id: int | None = None
    images: list[PendingImage] = field(default_factory=list)
    deadline: float = 0.0
    timer_task: asyncio.Task | None = None


class SubmissionCoordinator:
    """Pairs incoming Telegram images with a GPX file regardless of send order.

    Supports:
    - Images sent before GPX (within image_ttl_seconds)
    - Images and GPX sent together as a grouped document bundle
    - Images sent shortly after GPX (within wait_seconds, extended slightly on bursts)
    - Standalone GPX with no images
    """

    def __init__(
        self,
        process_callback,
        wait_seconds=15.0,
        image_ttl_seconds=600.0,
        extend_seconds=5.0,
        max_wait_seconds=60.0,
        clock=time.monotonic,
    ):
        self._process_callback = process_callback
        self.wait_seconds = float(wait_seconds)
        self.image_ttl_seconds = float(image_ttl_seconds)
        self.extend_seconds = float(extend_seconds)
        self.max_wait_seconds = float(max_wait_seconds)
        self._clock = clock
        self._pending_images: list[PendingImage] = []
        self._active_batch: GpxBatch | None = None
        self._in_flight_tasks: set[asyncio.Task] = set()
        self._processing_lock = asyncio.Lock()

    def configure(self, wait_seconds=None, image_ttl_seconds=None):
        if wait_seconds is not None:
            self.wait_seconds = float(wait_seconds)
        if image_ttl_seconds is not None:
            self.image_ttl_seconds = float(image_ttl_seconds)

    def prune_expired_images(self):
        if not self._pending_images:
            return
        now = self._clock()
        kept = []
        expired_paths = []
        for image in self._pending_images:
            if now - image.received_at <= self.image_ttl_seconds:
                kept.append(image)
            else:
                expired_paths.append(image.path)
        if expired_paths:
            logger.info("Discarding %d expired pending image(s) without a GPX file.", len(expired_paths))
            cleanup_files(expired_paths)
        self._pending_images = kept

    def add_image(self, path, message_id=None, grouped_id=None, caption=""):
        now = self._clock()
        self.prune_expired_images()
        item = PendingImage(
            path=path,
            received_at=now,
            message_id=message_id,
            grouped_id=grouped_id,
            caption=(caption or "").strip(),
        )

        if self._active_batch is not None:
            if not self._contains_message_id(self._active_batch.images, message_id):
                self._active_batch.images.append(item)
                logger.info(
                    "Attached image to active GPX batch (%s): %s (total: %d)",
                    os.path.basename(self._active_batch.gpx_file_path),
                    os.path.basename(path),
                    len(self._active_batch.images),
                )
                self._maybe_extend_active_timer(now)
            return

        if not self._contains_message_id(self._pending_images, message_id):
            self._pending_images.append(item)
            logger.info(
                "Buffered pending image for upcoming GPX: %s (buffered: %d)",
                os.path.basename(path),
                len(self._pending_images),
            )

    async def add_gpx(self, gpx_file_path, message_id=None, grouped_id=None):
        now = self._clock()
        self.prune_expired_images()

        previous_batch = None
        if self._active_batch is not None:
            previous_batch = self._detach_active_batch()

        attached = list(self._pending_images)
        self._pending_images.clear()
        batch = GpxBatch(
            gpx_file_path=gpx_file_path,
            received_at=now,
            message_id=message_id,
            grouped_id=grouped_id,
            images=attached,
        )

        if self.wait_seconds <= 0:
            if previous_batch is not None:
                await self._run_batch(previous_batch)
            await self._run_batch(batch)
            return

        self._active_batch = batch
        batch.deadline = now + self.wait_seconds
        self._schedule_timer(batch, self.wait_seconds)
        logger.info(
            "Queued GPX %s with %d pre-attached image(s); waiting %.1fs for additional images.",
            os.path.basename(gpx_file_path),
            len(attached),
            self.wait_seconds,
        )

        if previous_batch is not None:
            self._spawn_in_flight(self._run_batch(previous_batch))

    async def flush(self):
        """Immediately process any waiting GPX batch and await in-flight tasks in FIFO order."""
        if self._in_flight_tasks:
            await asyncio.gather(*list(self._in_flight_tasks), return_exceptions=True)
        if self._active_batch is not None:
            batch = self._detach_active_batch()
            await self._run_batch(batch)
        if self._in_flight_tasks:
            await asyncio.gather(*list(self._in_flight_tasks), return_exceptions=True)

    def reset(self):
        """Cancel pending timers and clear state (primarily for tests)."""
        if self._active_batch is not None:
            self._detach_active_batch()
        self._pending_images.clear()
        for task in list(self._in_flight_tasks):
            if not task.done():
                task.cancel()
        self._in_flight_tasks.clear()

    @staticmethod
    def _contains_message_id(items, message_id):
        if message_id is None:
            return False
        return any(existing.message_id == message_id for existing in items)

    def _detach_active_batch(self):
        batch = self._active_batch
        self._active_batch = None
        if batch and batch.timer_task and not batch.timer_task.done():
            current = asyncio.current_task()
            if batch.timer_task is not current:
                batch.timer_task.cancel()
        return batch

    def _maybe_extend_active_timer(self, now):
        batch = self._active_batch
        if batch is None or self.wait_seconds <= 0:
            return
        min_remaining = min(self.extend_seconds, self.wait_seconds)
        max_deadline = batch.received_at + max(self.max_wait_seconds, self.wait_seconds)
        remaining = batch.deadline - now
        if remaining < min_remaining and batch.deadline < max_deadline:
            new_deadline = min(now + min_remaining, max_deadline)
            delay = max(0.0, new_deadline - now)
            batch.deadline = new_deadline
            self._schedule_timer(batch, delay)

    def _schedule_timer(self, batch, delay):
        if batch.timer_task and not batch.timer_task.done():
            current = asyncio.current_task()
            if batch.timer_task is not current:
                batch.timer_task.cancel()
        batch.timer_task = asyncio.create_task(self._wait_and_flush(batch, delay))

    async def _wait_and_flush(self, batch, delay):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._active_batch is not batch:
            return
        self._active_batch = None
        await self._run_batch(batch)

    def _spawn_in_flight(self, coro):
        task = asyncio.create_task(coro)
        self._in_flight_tasks.add(task)
        task.add_done_callback(self._in_flight_tasks.discard)
        return task

    async def _run_batch(self, batch):
        ordered_images = sorted(
            batch.images,
            key=lambda img: (img.message_id is None, img.message_id or 0, img.received_at),
        )
        async with self._processing_lock:
            try:
                await self._process_callback(batch.gpx_file_path, ordered_images)
            except Exception:
                logger.exception("Unhandled error while processing GPX batch: %s", batch.gpx_file_path)
