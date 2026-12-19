from __future__ import annotations

import json
import logging
from typing import Any, Optional

import pika

from app.config import Settings, get_settings
from app.services.rabbitmq.connection import connect, declare_topology

logger = logging.getLogger(__name__)


class BatchJobPublisher:
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()

    def purge_verify_queue(self) -> int:
        """Remove all ready messages from the main verify queue."""
        connection = connect(self.settings)
        try:
            channel = connection.channel()
            queue = declare_topology(channel, self.settings)
            result = channel.queue_purge(queue=queue)
            purged = int(getattr(result.method, "message_count", 0) or 0)
            logger.info("Purged %s existing messages from queue=%s", purged, queue)
            return purged
        finally:
            connection.close()

    def publish_jobs(
        self,
        messages: list[dict[str, Any]],
        *,
        purge_existing: bool = False,
    ) -> tuple[int, int]:
        """
        Publish jobs to the verify queue.
        When purge_existing=True, resets the queue first on the same connection.
        Returns (published_count, purged_count).
        """
        if not messages and not purge_existing:
            return 0, 0
        connection = connect(self.settings)
        try:
            channel = connection.channel()
            queue = declare_topology(channel, self.settings)
            purged = 0
            if purge_existing:
                res = channel.queue_purge(queue=queue)
                purged = int(getattr(res.method, "message_count", 0) or 0)
                logger.info("Reset queue=%s (purged %s existing messages)", queue, purged)
            if not messages:
                return 0, purged
            channel.confirm_delivery()
            published = 0
            for message in messages:
                body = json.dumps(message, default=str).encode("utf-8")
                channel.basic_publish(
                    exchange="",
                    routing_key=queue,
                    body=body,
                    properties=pika.BasicProperties(
                        delivery_mode=2,
                        content_type="application/json",
                    ),
                )
                published += 1
            logger.info("Published %s jobs to queue=%s", published, queue)
            return published, purged
        finally:
            connection.close()
