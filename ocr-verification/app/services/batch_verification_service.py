from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from app.auth_context import (
    get_request_api_key,
    get_request_app_id,
    get_request_authorization,
)
from app.config import Settings, get_settings
from app.models.verification_models import (
    BatchTransactionOutcome,
    BatchVerifyRequest,
    BatchVerifyResponse,
    VerificationDecision,
)
from app.services.auth_token_store import auth_token_store
from app.services.batch_job_tracker import batch_job_tracker
from app.services.email_service import EmailService
from app.services.network_errors import AuthExpiredError, TransientNetworkError
from app.services.rabbitmq.publisher import BatchJobPublisher
from app.services.transaction_service import TransactionService
from app.services.transaction_verification_service import TransactionVerificationService

logger = logging.getLogger(__name__)

# Serialize background RabbitMQ queue reset + refill so rapid Angular clicks never race
_rabbitmq_enqueue_lock = threading.Lock()


class BatchVerificationService:
    def __init__(
        self,
        settings: Optional[Settings] = None,
        transaction_service: Optional[TransactionService] = None,
        verification_service: Optional[TransactionVerificationService] = None,
        email_service: Optional[EmailService] = None,
    ):
        self.settings = settings or get_settings()
        self.transaction_service = transaction_service or TransactionService(self.settings)
        self.verification_service = verification_service or TransactionVerificationService(
            self.settings
        )
        self.email_service = email_service or EmailService(self.settings)

    @staticmethod
    def _transaction_id(item: dict) -> str:
        return str(item.get("_id") or item.get("id") or "")

    def _is_ocr_verified(self, item: dict) -> bool:
        """True only when Finance flag is explicitly true."""
        flag_field = self.settings.verified_flag_field or "isOCRVerified"
        return item.get(flag_field) is True

    @staticmethod
    def _attachment_file_ids(item: dict) -> list[str]:
        attachments = item.get("attachments") or []
        if not isinstance(attachments, list):
            return []
        file_ids: list[str] = []
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            file_id = attachment.get("fileId")
            if file_id is None or file_id == "" or file_id == 0:
                continue
            file_ids.append(str(file_id))
        return file_ids

    def _sync_request_auth_to_store(self) -> None:
        """Keep worker-visible token store aligned with the calling /batch request."""
        auth_token_store.update(
            authorization=get_request_authorization(),
            app_id=get_request_app_id(),
            api_key=get_request_api_key(),
        )

    def run(self, request: BatchVerifyRequest) -> BatchVerifyResponse:
        self._sync_request_auth_to_store()
        if self.settings.batch_use_rabbitmq:
            return self._run_rabbitmq(request)
        return self._run_sync(request)

    def _fetch_transactions(self, request: BatchVerifyRequest) -> tuple[list[dict[str, Any]], BatchVerifyResponse]:
        response = BatchVerifyResponse(
            companyId=request.companyId,
            periodId=request.periodId,
            modifiedDate=request.modifiedDate,
            email_to=self.settings.mail_to,
            mode="rabbitmq" if self.settings.batch_use_rabbitmq else "sync",
        )
        try:
            logger.info(
                "Starting batch verify companyId=%s periodId=%s "
                "(modifiedDate from Angular ignored for GetAll)=%s mode=%s",
                request.companyId,
                request.periodId,
                request.modifiedDate,
                response.mode,
            )
            transactions = self.transaction_service.list_transactions(
                company_id=request.companyId,
                period_id=request.periodId,
                modified_date=None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Batch fetch failed")
            response.message = f"Failed to fetch transactions: {exc}"
            response.email_sent, response.email_error = self._send_summary(response)
            return [], response

        response.total_fetched = len(transactions)
        if not transactions:
            response.message = "No transactions returned for the given filters"
            response.email_sent, response.email_error = self._send_summary(response)
            return [], response

        if self.settings.batch_only_unverified:
            before = len(transactions)
            already_verified = sum(1 for item in transactions if self._is_ocr_verified(item))
            transactions = [
                item for item in transactions if not self._is_ocr_verified(item)
            ]
            response.skipped += already_verified
            logger.info(
                "UNVERIFIED FILTER: isOCRVerified!=true → %s of %s fetched "
                "(skipped already-verified=%s)",
                len(transactions),
                before,
                already_verified,
            )
            if not transactions:
                response.message = (
                    f"No unverified transactions (isOCRVerified=false) to process "
                    f"(fetched={before}, already_verified={already_verified})"
                )
                response.email_sent, response.email_error = self._send_summary(response)
                return [], response

        test_txn_id = (self.settings.batch_test_transaction_id or "").strip()
        if test_txn_id:
            before = len(transactions)
            transactions = [
                item
                for item in transactions
                if self._transaction_id(item) == test_txn_id
            ]
            logger.info(
                "TEST FILTER: batch limited to transaction_id=%s (%s of %s fetched)",
                test_txn_id,
                len(transactions),
                before,
            )
            if not transactions:
                response.message = (
                    f"TEST FILTER: transaction {test_txn_id} not found in fetched list "
                    f"(fetched={before})"
                )
                response.email_sent, response.email_error = self._send_summary(response)
                return [], response

        return transactions, response

    def _enqueue_rabbitmq_background(
        self,
        *,
        job_id: str,
        messages: list[dict[str, Any]],
        total_fetched: int,
        skipped: int,
    ) -> None:
        """Reset RabbitMQ queue and publish fresh GetAll messages off the HTTP thread."""
        with _rabbitmq_enqueue_lock:
            if batch_job_tracker.is_superseded(job_id):
                logger.info(
                    "Skipping background RabbitMQ publish for job_id=%s (superseded by newer request)",
                    job_id,
                )
                return
            try:
                published, purged = BatchJobPublisher(self.settings).publish_jobs(
                    messages,
                    purge_existing=True,
                )
                if not messages:
                    batch_job_tracker._update_job(
                        job_id,
                        status="COMPLETED",
                        message=(
                            f"RabbitMQ queue reset (purged={purged}); no transactions with "
                            f"attachments to queue (fetched={total_fetched}, skipped={skipped})"
                        ),
                    )
                else:
                    batch_job_tracker._update_job(
                        job_id,
                        message=(
                            f"Queued {published} transaction(s) on RabbitMQ "
                            f"(reset purged={purged}, fetched={total_fetched}, skipped={skipped})"
                        ),
                    )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Background RabbitMQ reset/publish failed for job_id=%s", job_id)
                batch_job_tracker._update_job(
                    job_id,
                    status="FAILED",
                    message=f"Failed to reset/publish batch jobs to RabbitMQ: {exc}",
                )

    def _run_rabbitmq(self, request: BatchVerifyRequest) -> BatchVerifyResponse:
        transactions, response = self._fetch_transactions(request)
        if not transactions and response.message:
            if not response.message.startswith("Failed to fetch transactions:"):
                batch_job_tracker.supersede_active_jobs()

                def _purge_empty() -> None:
                    with _rabbitmq_enqueue_lock:
                        try:
                            BatchJobPublisher(self.settings).purge_verify_queue()
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Could not purge RabbitMQ queue on empty batch: %s", exc)

                threading.Thread(
                    target=_purge_empty,
                    name="ocr-rmq-purge-empty",
                    daemon=True,
                ).start()
                response.message = f"{response.message} (resetting RabbitMQ queue in background)"
            return response

        messages: list[dict[str, Any]] = []
        # Preserve skips from fetch filters (e.g. already isOCRVerified=true)
        skipped = int(response.skipped or 0)
        for item in transactions:
            txn_id = self._transaction_id(item)
            file_ids = self._attachment_file_ids(item)
            if not txn_id:
                skipped += 1
                response.results.append(
                    BatchTransactionOutcome(
                        transaction_id="",
                        status="SKIPPED",
                        message="Transaction missing _id",
                    )
                )
                continue
            if not file_ids:
                skipped += 1
                response.results.append(
                    BatchTransactionOutcome(
                        transaction_id=txn_id,
                        status="SKIPPED",
                        message="No attachments/fileIds on transaction",
                        file_ids=[],
                    )
                )
                continue
            messages.append(
                {
                    "transaction_id": txn_id,
                    "force": request.force,
                    "company_id": request.companyId,
                    "period_id": request.periodId,
                    "transaction": item,
                    "file_ids": file_ids,
                }
            )

        # Reset previous active batch jobs and enqueue off the HTTP request thread
        superseded = batch_job_tracker.supersede_active_jobs()
        if superseded:
            logger.info("Marked %s previous active batch job(s) as SUPERSEDED", superseded)

        job_id = batch_job_tracker.create_job(
            company_id=request.companyId,
            period_id=request.periodId,
            total_queued=len(messages),
            skipped=skipped,
            message=(
                f"Resetting RabbitMQ queue and queueing {len(messages)} transaction(s)"
                if messages
                else f"Resetting RabbitMQ queue; no transactions with attachments (fetched={response.total_fetched}, skipped={skipped})"
            ),
        )

        for message in messages:
            message["job_id"] = job_id

        # Respond immediately to Angular right after GetAll; reset + publish runs in background
        enqueue_thread = threading.Thread(
            target=self._enqueue_rabbitmq_background,
            kwargs={
                "job_id": job_id,
                "messages": messages,
                "total_fetched": response.total_fetched,
                "skipped": skipped,
            },
            name=f"ocr-rmq-enqueue-{job_id[:8]}",
            daemon=True,
        )
        enqueue_thread.start()

        response.batch_job_id = job_id
        response.mode = "rabbitmq"
        response.queued = len(messages)
        response.processed = len(messages)
        response.skipped = skipped
        if not messages:
            response.message = (
                f"Fetched {response.total_fetched} transaction(s); resetting RabbitMQ queue in background "
                f"(0 with attachments to queue, skipped={skipped}). job_id={job_id}"
            )
            return response

        response.message = (
            f"Fetched {response.total_fetched} transaction(s); resetting RabbitMQ queue and queueing "
            f"{len(messages)} transaction(s) in background (skipped={skipped}"
            f"{', includes already isOCRVerified=true' if self.settings.batch_only_unverified else ''}). "
            f"job_id={job_id}. Poll GET /api/transaction-verification/batch/jobs/{job_id}"
        )
        return response

    def _run_sync(self, request: BatchVerifyRequest) -> BatchVerifyResponse:
        transactions, response = self._fetch_transactions(request)
        if not transactions and response.message:
            return response

        for item in transactions:
            txn_id = self._transaction_id(item)
            file_ids = self._attachment_file_ids(item)

            if not txn_id:
                response.skipped += 1
                response.results.append(
                    BatchTransactionOutcome(
                        transaction_id="",
                        status="SKIPPED",
                        message="Transaction missing _id",
                    )
                )
                continue

            if not file_ids:
                response.skipped += 1
                response.results.append(
                    BatchTransactionOutcome(
                        transaction_id=txn_id,
                        status="SKIPPED",
                        message="No attachments/fileIds on transaction",
                        file_ids=[],
                    )
                )
                continue

            response.processed += 1
            try:
                result = self.verification_service.verify(
                    txn_id,
                    force=request.force,
                    transaction_payload=item,
                )
                if result.decision == VerificationDecision.VERIFIED:
                    response.completed += 1
                    response.results.append(
                        BatchTransactionOutcome(
                            transaction_id=txn_id,
                            status="COMPLETED",
                            decision=result.decision.value,
                            status_updated=result.status_updated,
                            file_ids=file_ids,
                            message=result.message,
                        )
                    )
                else:
                    response.failed += 1
                    failure_errors = list(result.errors or [])
                    if not failure_errors and result.message:
                        failure_errors = [result.message]
                    response.results.append(
                        BatchTransactionOutcome(
                            transaction_id=txn_id,
                            status="FAILED",
                            decision=result.decision.value,
                            status_updated=False,
                            file_ids=file_ids,
                            message=result.message or f"Decision {result.decision.value}",
                            errors=failure_errors,
                        )
                    )
            except (TransientNetworkError, AuthExpiredError) as exc:
                logger.warning("Sync batch transient/auth for %s: %s", txn_id, exc)
                response.failed += 1
                response.results.append(
                    BatchTransactionOutcome(
                        transaction_id=txn_id,
                        status="FAILED",
                        decision=VerificationDecision.MANUAL_REVIEW.value,
                        status_updated=False,
                        file_ids=file_ids,
                        message="Transient network/auth error — retry later (not EXTRACTION_FAILED)",
                        errors=[str(exc)],
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Batch verification failed for %s", txn_id)
                response.failed += 1
                response.results.append(
                    BatchTransactionOutcome(
                        transaction_id=txn_id,
                        status="FAILED",
                        decision=VerificationDecision.EXTRACTION_FAILED.value,
                        status_updated=False,
                        file_ids=file_ids,
                        message="Skipped PUT due to processing error",
                        errors=[str(exc)],
                    )
                )

        response.message = (
            f"Batch complete. fetched={response.total_fetched}, "
            f"processed={response.processed}, completed={response.completed}, "
            f"failed={response.failed}, skipped={response.skipped}"
        )
        response.email_sent, response.email_error = self._send_summary(response)
        if not response.email_sent and response.email_error:
            response.message = f"{response.message}. {response.email_error}"
        return response

    def _send_summary(self, response: BatchVerifyResponse) -> tuple[bool, Optional[str]]:
        subject = (
            f"OCR Batch Verification Summary | company={response.companyId} "
            f"| period={response.periodId}"
        )
        lines = [
            "OCR Transaction Batch Verification Summary",
            "",
            f"Company ID: {response.companyId}",
            f"Period ID: {response.periodId}",
            f"Modified Date: {response.modifiedDate or '(all)'}",
            f"Mode: {response.mode}",
            f"Batch job ID: {response.batch_job_id or '-'}",
            "",
            f"Total fetched: {response.total_fetched}",
            f"Processed (with attachments): {response.processed}",
            f"Queued: {response.queued}",
            f"Completed (VERIFIED + updated): {response.completed}",
            f"Failed / not updated: {response.failed}",
            f"Skipped (no attachments / invalid): {response.skipped}",
            "",
            "Details:",
        ]
        for item in response.results:
            lines.append(
                f"- {item.transaction_id or '(missing id)'} | {item.status} | "
                f"decision={item.decision or '-'} | files={','.join(item.file_ids) or '-'} | "
                f"{item.message}"
            )
            for err in item.errors:
                lines.append(f"    error: {err}")

        body = "\n".join(lines)
        return self.email_service.send_batch_summary(subject=subject, body=body)
