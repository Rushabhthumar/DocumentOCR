from __future__ import annotations

import functools
import json
import logging
import threading
import time
from typing import Any, Optional

from pika.exceptions import AMQPConnectionError, AMQPError, ChannelWrongStateError, StreamLostError

from app.auth_context import clear_request_auth, set_request_auth
from app.config import Settings, get_settings
from app.models.verification_models import VerificationDecision
from app.services.auth_token_store import auth_token_store
from app.services.batch_job_tracker import batch_job_tracker
from app.services.batch_pause_controller import batch_pause_controller
from app.services.network_errors import AuthExpiredError, TransientNetworkError
from app.services.rabbitmq.connection import connect, declare_topology, format_amqp_error
from app.services.token_renew_service import token_renew_service
from app.services.transaction_verification_service import TransactionVerificationService

logger = logging.getLogger(__name__)


def _is_amqp_connection_error(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (StreamLostError, ChannelWrongStateError, AMQPConnectionError, ConnectionResetError),
    ) or (
        isinstance(exc, AMQPError)
        and ("connection" in str(exc).lower() or "stream" in str(exc).lower())
    )


# PaddleOCR / native libs are not multi-thread safe — serialize verify() in-process.
_verify_lock = threading.Lock()


class BatchVerifyConsumer:
    """
    RabbitMQ consumer aligned with .NET ExecuteAsync pattern:

      - Declare main queue with DLX args
      - Declare dead exchange + failed queue + bind
      - BasicConsume(autoAck=false)
      - Offloads OCR work to a worker thread so pika keeps processing AMQP heartbeats
      - success  -> BasicAck (scheduled on pika I/O thread)
      - hard fail -> BasicNack(requeue=false)  # routes to failed queue via DLX
      - transient DNS/401 -> BasicNack(requeue=true)  # retry (OCR-specific)
    """

    def __init__(
        self,
        *,
        worker_id: int,
        settings: Optional[Settings] = None,
        stop_event: Optional[threading.Event] = None,
    ):
        self.worker_id = worker_id
        self.settings = settings or get_settings()
        self.stop_event = stop_event or threading.Event()
        self.verification_service = TransactionVerificationService(self.settings)
        self.connected = False
        self.last_error: Optional[str] = None

    def run_forever(self) -> None:
        while not self.stop_event.is_set():
            try:
                self._consume_until_error()
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                self.last_error = format_amqp_error(exc)
                if self.stop_event.is_set():
                    break
                logger.exception(
                    "Worker %s RabbitMQ loop error: %s — reconnect in 5s",
                    self.worker_id,
                    self.last_error,
                )
                time.sleep(5)

    def _consume_until_error(self) -> None:
        connection = connect(self.settings)
        channel = connection.channel()
        queue = declare_topology(channel, self.settings)
        channel.basic_qos(prefetch_count=max(1, int(self.settings.rabbitmq_prefetch)))
        self.connected = True
        self.last_error = None

        logger.info(
            "Worker %s consuming queue=%s (failed=%s dlx=%s)",
            self.worker_id,
            queue,
            self.settings.rabbitmq_queue_failed,
            self.settings.rabbitmq_dead_exchange,
        )

        def _finish_delivery(ch, delivery_tag: int, action: str, requeue: bool = False) -> None:
            if not ch.is_open:
                logger.warning(
                    "Worker %s channel closed before %s tag=%s",
                    self.worker_id,
                    action,
                    delivery_tag,
                )
                return
            if action == "ack":
                ch.basic_ack(delivery_tag=delivery_tag, multiple=False)
            else:
                ch.basic_nack(delivery_tag=delivery_tag, multiple=False, requeue=requeue)

        def _handle_job(ch, delivery_tag: int, body: bytes) -> None:
            batch_pause_controller.wait_if_paused()
            payload: dict[str, Any] = {}
            try:
                payload = json.loads(body.decode("utf-8"))
                self._process(payload)
                if connection.is_open:
                    connection.add_callback_threadsafe(
                        functools.partial(_finish_delivery, ch, delivery_tag, "ack", False)
                    )
            except (TransientNetworkError, AuthExpiredError) as exc:
                logger.warning(
                    "Worker %s transient/auth for %s: %s — requeue",
                    self.worker_id,
                    payload.get("transaction_id"),
                    exc,
                )
                if isinstance(exc, AuthExpiredError):
                    try:
                        token_renew_service.pause_renew_resume(reason="worker_401")
                    except Exception:  # noqa: BLE001
                        logger.exception("Token renew failed after worker 401")
                time.sleep(2)
                if connection.is_open:
                    connection.add_callback_threadsafe(
                        functools.partial(_finish_delivery, ch, delivery_tag, "nack", True)
                    )
            except Exception as exc:  # noqa: BLE001
                if _is_amqp_connection_error(exc):
                    logger.warning(
                        "Worker %s AMQP lost during %s: %s — reconnect/requeue",
                        self.worker_id,
                        payload.get("transaction_id"),
                        exc,
                    )
                    if connection.is_open:
                        connection.add_callback_threadsafe(
                            functools.partial(_finish_delivery, ch, delivery_tag, "nack", True)
                        )
                    return

                logger.exception(
                    "Worker %s failed txn %s — nack to dead-letter/failed queue",
                    self.worker_id,
                    payload.get("transaction_id"),
                )
                job_id = str(payload.get("job_id") or "")
                txn_id = str(payload.get("transaction_id") or "")
                if job_id and txn_id:
                    batch_job_tracker.record_item(
                        job_id=job_id,
                        transaction_id=txn_id,
                        status="FAILED",
                        decision=VerificationDecision.EXTRACTION_FAILED.value,
                        message="Worker processing error — sent to failed queue",
                        errors=[str(exc)],
                    )
                if connection.is_open:
                    connection.add_callback_threadsafe(
                        functools.partial(_finish_delivery, ch, delivery_tag, "nack", False)
                    )

        def on_message(ch, method, _properties, body: bytes) -> None:
            if self.stop_event.is_set():
                if ch.is_open:
                    ch.basic_nack(delivery_tag=method.delivery_tag, multiple=False, requeue=True)
                    ch.stop_consuming()
                return

            # Run OCR in a background thread so this pika thread keeps pumping heartbeats
            worker_thread = threading.Thread(
                target=_handle_job,
                args=(ch, method.delivery_tag, body),
                name=f"ocr-rmq-job-{self.worker_id}",
                daemon=True,
            )
            worker_thread.start()

        channel.basic_consume(queue=queue, on_message_callback=on_message, auto_ack=False)
        try:
            while not self.stop_event.is_set():
                connection.process_data_events(time_limit=1)
        finally:
            self.connected = False
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass

    def _process(self, payload: dict[str, Any]) -> None:
        job_id = str(payload.get("job_id") or "")
        txn_id = str(payload.get("transaction_id") or "")
        force = bool(payload.get("force", True))
        raw_txn = payload.get("transaction")
        # Empty dict must not skip Finance GetTransaction (no attachments → false DOCUMENT_NOT_FOUND).
        transaction_payload = raw_txn if isinstance(raw_txn, dict) and raw_txn else None

        if not txn_id:
            raise ValueError("Queue message missing transaction_id")

        if job_id and batch_job_tracker.is_superseded(job_id):
            logger.info(
                "Worker %s skipping %s (job_id=%s superseded by newer batch reset)",
                self.worker_id,
                txn_id,
                job_id,
            )
            return

        snap = auth_token_store.snapshot()
        set_request_auth(snap.get("authorization"), snap.get("app_id"), snap.get("api_key"))
        try:
            if job_id:
                batch_job_tracker.mark_running(job_id)
            with _verify_lock:
                result = self.verification_service.verify(
                    txn_id,
                    force=force,
                    transaction_payload=transaction_payload,
                )
            if result.decision == VerificationDecision.VERIFIED:
                status = "COMPLETED"
            else:
                status = "FAILED"
            errors = list(result.errors or [])
            if not errors and result.message and status == "FAILED":
                errors = [result.message]
            if job_id:
                batch_job_tracker.record_item(
                    job_id=job_id,
                    transaction_id=txn_id,
                    status=status,
                    decision=result.decision.value,
                    message=result.message or "",
                    errors=errors,
                )
            logger.info(
                "Worker %s finished %s decision=%s",
                self.worker_id,
                txn_id,
                result.decision.value,
            )
        finally:
            clear_request_auth()


class RabbitMQWorkerManager:
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._consumers: list[BatchVerifyConsumer] = []

    def start(self) -> None:
        self.settings = get_settings()
        if not self.settings.batch_use_rabbitmq:
            logger.info("RabbitMQ workers not started (BATCH_USE_RABBITMQ=false)")
            return
        count = max(1, int(self.settings.rabbitmq_worker_count))
        self._stop.clear()
        self._consumers.clear()
        for i in range(count):
            consumer = BatchVerifyConsumer(
                worker_id=i + 1,
                settings=self.settings,
                stop_event=self._stop,
            )
            thread = threading.Thread(
                target=consumer.run_forever,
                name=f"ocr-rmq-worker-{i + 1}",
                daemon=True,
            )
            thread.start()
            self._consumers.append(consumer)
            self._threads.append(thread)
        logger.info("Started %s RabbitMQ verification workers", count)

    def status(self) -> dict[str, Any]:
        return {
            "started": len(self._threads) > 0,
            "aliveThreads": sum(1 for t in self._threads if t.is_alive()),
            "connectedWorkers": sum(1 for c in self._consumers if c.connected),
            "workerErrors": [
                {"workerId": c.worker_id, "error": c.last_error}
                for c in self._consumers
                if c.last_error
            ],
        }

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads.clear()
        self._consumers.clear()
        logger.info("RabbitMQ workers stopped")


rabbitmq_worker_manager = RabbitMQWorkerManager()
