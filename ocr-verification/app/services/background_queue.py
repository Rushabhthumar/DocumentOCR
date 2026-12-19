from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

from app.auth_context import clear_request_auth, set_request_auth
from app.config import Settings, get_settings
from app.models.verification_models import VerificationDecision
from app.services.auth_token_store import auth_token_store
from app.services.batch_job_tracker import batch_job_tracker
from app.services.batch_pause_controller import batch_pause_controller
from app.services.network_errors import AuthExpiredError, TransientNetworkError
from app.services.token_renew_service import token_renew_service
from app.services.transaction_verification_service import TransactionVerificationService

logger = logging.getLogger(__name__)

# PaddleOCR / native libs are not multi-thread safe — serialize verify() in-process.
_verify_lock = threading.Lock()


class BackgroundQueueManager:
    """
    Pure-Python in-process background queue (replaces external RabbitMQ).

    Features:
      - Instant reset + refill on every new Angular /batch request
      - One-by-one background verification with PaddleOCR serialization
      - Transient network / 401 retry with automatic token renewal
      - Skips superseded jobs if a newer /batch request arrives while an old item was queued
      - Tracks failed items and exposes live queue status for monitoring
    """

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: deque[dict[str, Any]] = deque()
        self._failed: deque[dict[str, Any]] = deque(maxlen=500)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._in_flight: dict[int, dict[str, Any]] = {}
        self._max_transient_retries = 5

    def start(self) -> None:
        self.settings = get_settings()
        if not self.settings.batch_use_background_queue:
            logger.info("Background queue workers not started (BATCH_USE_BACKGROUND_QUEUE=false)")
            return
        with self._lock:
            alive = [t for t in self._threads if t.is_alive()]
            if alive:
                self._threads = alive
                return
            self._stop.clear()
            count = max(1, int(self.settings.background_queue_workers))
            self._threads = []
            for i in range(count):
                worker_id = i + 1
                thread = threading.Thread(
                    target=self._worker_loop,
                    args=(worker_id,),
                    name=f"ocr-bg-worker-{worker_id}",
                    daemon=True,
                )
                thread.start()
                self._threads.append(thread)
        logger.info("Started %s pure-Python background verification worker(s)", count)

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=5)
        with self._lock:
            self._threads.clear()
            self._in_flight.clear()
        logger.info("Background verification workers stopped")

    def purge(self) -> int:
        """Clear all pending items from the queue."""
        with self._cond:
            purged = len(self._queue)
            self._queue.clear()
        logger.info("Purged %s pending item(s) from background queue", purged)
        return purged

    def reset_and_enqueue(self, messages: list[dict[str, Any]]) -> tuple[int, int]:
        """
        Atomically clear pending items and enqueue fresh GetAll transactions.
        Returns (queued_count, purged_count).
        """
        # Ensure worker thread is running even if called before lifespan in tests
        if not any(t.is_alive() for t in self._threads) and self.settings.batch_use_background_queue:
            self.start()

        with self._cond:
            purged = len(self._queue)
            self._queue.clear()
            for msg in messages:
                item = dict(msg)
                item.setdefault("_retries", 0)
                self._queue.append(item)
            queued = len(messages)
            if queued:
                self._cond.notify_all()
        logger.info(
            "Background queue reset (purged=%s) and enqueued %s transaction(s)",
            purged,
            queued,
        )
        return queued, purged

    def pending_count(self) -> int:
        with self._lock:
            return len(self._queue)

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = sum(1 for t in self._threads if t.is_alive())
            in_flight = [
                {
                    "workerId": wid,
                    "jobId": info.get("job_id"),
                    "transactionId": info.get("transaction_id"),
                    "startedAt": info.get("started_at"),
                }
                for wid, info in self._in_flight.items()
            ]
            recent_failures = list(self._failed)[-20:]
            return {
                "enabled": bool(self.settings.batch_use_background_queue),
                "running": alive > 0,
                "configuredWorkers": (
                    self.settings.background_queue_workers
                    if self.settings.batch_use_background_queue
                    else 0
                ),
                "aliveWorkers": alive,
                "pendingMessages": len(self._queue),
                "processingCount": len(in_flight),
                "inFlight": in_flight,
                "failedCount": len(self._failed),
                "recentFailures": recent_failures,
            }

    def _worker_loop(self, worker_id: int) -> None:
        verification_service = TransactionVerificationService(self.settings)
        logger.info("Background worker %s ready", worker_id)
        while not self._stop.is_set():
            with self._cond:
                while not self._queue and not self._stop.is_set():
                    self._cond.wait(timeout=1.0)
                if self._stop.is_set():
                    break
                if not self._queue:
                    continue
                payload = self._queue.popleft()
                self._in_flight[worker_id] = {
                    "job_id": payload.get("job_id"),
                    "transaction_id": payload.get("transaction_id"),
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }

            try:
                batch_pause_controller.wait_if_paused()
                if self._stop.is_set():
                    break
                self._process(worker_id, verification_service, payload)
            except (TransientNetworkError, AuthExpiredError) as exc:
                txn_id = str(payload.get("transaction_id") or "")
                job_id = str(payload.get("job_id") or "")
                retries = int(payload.get("_retries") or 0) + 1
                logger.warning(
                    "Worker %s transient/auth for %s (attempt %s/%s): %s",
                    worker_id,
                    txn_id,
                    retries,
                    self._max_transient_retries,
                    exc,
                )
                if isinstance(exc, AuthExpiredError):
                    try:
                        token_renew_service.pause_renew_resume(reason="worker_401")
                    except Exception:  # noqa: BLE001
                        logger.exception("Token renew failed after worker 401")
                time.sleep(2)
                if retries <= self._max_transient_retries and not batch_job_tracker.is_superseded(job_id):
                    payload["_retries"] = retries
                    with self._cond:
                        self._queue.append(payload)
                        self._cond.notify()
                else:
                    self._record_hard_failure(worker_id, payload, exc)
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "Worker %s failed txn %s",
                    worker_id,
                    payload.get("transaction_id"),
                )
                self._record_hard_failure(worker_id, payload, exc)
            finally:
                with self._lock:
                    self._in_flight.pop(worker_id, None)

    def _record_hard_failure(
        self,
        worker_id: int,
        payload: dict[str, Any],
        exc: BaseException,
    ) -> None:
        job_id = str(payload.get("job_id") or "")
        txn_id = str(payload.get("transaction_id") or "")
        if job_id and txn_id and not batch_job_tracker.is_superseded(job_id):
            batch_job_tracker.record_item(
                job_id=job_id,
                transaction_id=txn_id,
                status="FAILED",
                decision=VerificationDecision.EXTRACTION_FAILED.value,
                message="Worker processing error",
                errors=[str(exc)],
            )
        with self._lock:
            self._failed.append(
                {
                    "workerId": worker_id,
                    "jobId": job_id,
                    "transactionId": txn_id,
                    "error": str(exc),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )

    def _process(
        self,
        worker_id: int,
        verification_service: TransactionVerificationService,
        payload: dict[str, Any],
    ) -> None:
        job_id = str(payload.get("job_id") or "")
        txn_id = str(payload.get("transaction_id") or "")
        force = bool(payload.get("force", True))
        raw_txn = payload.get("transaction")
        transaction_payload = raw_txn if isinstance(raw_txn, dict) and raw_txn else None

        if not txn_id:
            raise ValueError("Queue message missing transaction_id")

        if job_id and batch_job_tracker.is_superseded(job_id):
            logger.info(
                "Worker %s skipping %s (job_id=%s superseded by newer batch reset)",
                worker_id,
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
                result = verification_service.verify(
                    txn_id,
                    force=force,
                    transaction_payload=transaction_payload,
                )
            if job_id and batch_job_tracker.is_superseded(job_id):
                logger.info(
                    "Worker %s finished %s but job_id=%s was superseded; not updating superseded job",
                    worker_id,
                    txn_id,
                    job_id,
                )
                return

            status = (
                "COMPLETED"
                if result.decision == VerificationDecision.VERIFIED
                else "FAILED"
            )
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
                worker_id,
                txn_id,
                result.decision.value,
            )
        finally:
            clear_request_auth()


background_queue_manager = BackgroundQueueManager()
