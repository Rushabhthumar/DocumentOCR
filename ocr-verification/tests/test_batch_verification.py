from unittest.mock import MagicMock

from app.models.verification_models import BatchVerifyRequest, VerificationDecision, VerificationResult
from app.services.batch_verification_service import BatchVerificationService


def test_batch_skips_no_attachments_and_completes_verified(tmp_path):
    from app.config import Settings

    settings = Settings(
        history_db_path=str(tmp_path / "h.db"),
        temp_dir=str(tmp_path / "temp"),
        smtp_enabled=False,
        mail_to="rutvik.d@gurukul.org",
        batch_test_transaction_id=None,
        batch_only_unverified=True,
        batch_use_background_queue=False,
    )
    txn_service = MagicMock()
    verify_service = MagicMock()
    email_service = MagicMock()
    email_service.send_batch_summary.return_value = (False, "SMTP not configured")

    txn_service.list_transactions.return_value = [
        {"_id": "t1", "attachments": []},
        {
            "_id": "t2",
            "attachments": [{"fileId": 11643, "name": "a.pdf"}],
        },
        {
            "_id": "t3",
            "attachments": [{"fileId": 1, "name": "b.pdf"}, {"fileId": 2, "name": "c.pdf"}],
        },
        {
            "_id": "t4",
            "isOCRVerified": True,
            "attachments": [{"fileId": 9, "name": "skip.pdf"}],
        },
    ]
    verify_service.verify.side_effect = [
        VerificationResult(
            transaction_id="t2",
            decision=VerificationDecision.VERIFIED,
            status_updated=True,
            message="ok",
        ),
        VerificationResult(
            transaction_id="t3",
            decision=VerificationDecision.MISMATCH,
            status_updated=False,
            message="date mismatch",
        ),
    ]

    service = BatchVerificationService(
        settings=settings,
        transaction_service=txn_service,
        verification_service=verify_service,
        email_service=email_service,
    )
    result = service.run(
        BatchVerifyRequest(
            companyId="comp1",
            modifiedDate="2026-11-01",
            periodId=79,
        )
    )

    assert result.total_fetched == 4
    # t4 already isOCRVerified=true + t1 no attachments
    assert result.skipped == 2
    assert result.processed == 2
    assert result.completed == 1
    assert result.failed == 1
    assert verify_service.verify.call_count == 2
    verified_ids = {call.kwargs["transaction_payload"]["_id"] for call in verify_service.verify.call_args_list}
    assert verified_ids == {"t2", "t3"}
    # modifiedDate from Angular must not be forwarded to Finance GetAll
    list_kwargs = txn_service.list_transactions.call_args.kwargs
    assert list_kwargs["company_id"] == "comp1"
    assert list_kwargs["period_id"] == 79
    assert list_kwargs.get("modified_date") in (None, "")
    # Batch passes GetAll item as transaction_payload (no per-id GetTransaction)
    first_kwargs = verify_service.verify.call_args_list[0].kwargs
    assert first_kwargs["transaction_payload"]["_id"] == "t2"
    assert first_kwargs["transaction_payload"]["attachments"][0]["fileId"] == 11643
    txn_service.get_transaction.assert_not_called()
    email_service.send_batch_summary.assert_called_once()


def test_normalize_list_shapes():
    from app.services.transaction_service import TransactionService

    assert len(TransactionService._normalize_transaction_list([{"_id": "1"}])) == 1
    assert len(TransactionService._normalize_transaction_list({"data": [{"_id": "1"}]})) == 1
    assert len(TransactionService._normalize_transaction_list({"items": [{"_id": "1"}]})) == 1
    assert TransactionService._normalize_transaction_list(None) == []


def test_auth_token_store_persists_across_instances(tmp_path):
    from app.services.auth_token_store import AuthTokenStore

    db_file = tmp_path / "auth_state.db"
    writer = AuthTokenStore(db_path=db_file)
    writer.update(authorization="abc123", app_id="app-1", api_key="key-1")

    reader = AuthTokenStore(db_path=db_file)
    snap = reader.snapshot()
    assert snap["authorization"] == "Bearer abc123"
    assert snap["app_id"] == "app-1"
    assert snap["api_key"] == "key-1"


def test_background_queue_batch_completes_when_zero_queueable(tmp_path, monkeypatch):
    from app.config import Settings
    from app.services.background_queue import background_queue_manager

    enqueue_calls = []

    def fake_reset_and_enqueue(messages):
        enqueue_calls.append(list(messages))
        return len(messages), 5

    monkeypatch.setattr(background_queue_manager, "reset_and_enqueue", fake_reset_and_enqueue)

    settings = Settings(
        history_db_path=str(tmp_path / "h.db"),
        temp_dir=str(tmp_path / "temp"),
        smtp_enabled=False,
        batch_test_transaction_id=None,
        batch_only_unverified=True,
        batch_use_background_queue=True,
    )
    txn_service = MagicMock()
    txn_service.list_transactions.return_value = [
        {"_id": "t1", "attachments": []},
    ]
    service = BatchVerificationService(settings=settings, transaction_service=txn_service)
    result = service.run(
        BatchVerifyRequest(
            companyId="6361fd27d71ad63f622706f0",
            modifiedDate="2026-03-31T18:30:00.000Z",
            periodId=79,
            force=True,
        )
    )
    assert result.mode == "queue"
    assert result.queued == 0
    assert result.skipped == 1
    assert result.batch_job_id is not None
    assert enqueue_calls == [[]]
    assert "purged=5" in result.message


def test_background_queue_resets_and_processes_items_one_by_one(tmp_path, monkeypatch):
    import threading
    from app.config import Settings
    from app.services.background_queue import BackgroundQueueManager
    from app.services.batch_job_tracker import batch_job_tracker

    settings = Settings(
        history_db_path=str(tmp_path / "h.db"),
        temp_dir=str(tmp_path / "temp"),
        smtp_enabled=False,
        batch_test_transaction_id=None,
        batch_only_unverified=True,
        batch_use_background_queue=True,
        background_queue_workers=1,
    )
    processed_ids = []
    all_done = threading.Event()

    def fake_verify(self, txn_id, *, force=False, transaction_payload=None):
        processed_ids.append(txn_id)
        if len(processed_ids) == 2:
            all_done.set()
        return VerificationResult(
            transaction_id=txn_id,
            decision=VerificationDecision.VERIFIED,
            status_updated=True,
            message="ok",
        )

    from app.services.transaction_verification_service import TransactionVerificationService
    monkeypatch.setattr(TransactionVerificationService, "verify", fake_verify)

    mgr = BackgroundQueueManager(settings)
    monkeypatch.setattr("app.services.batch_verification_service.background_queue_manager", mgr)

    # Pre-seed stale item to prove reset clears it
    mgr._queue.append({"job_id": "old-job", "transaction_id": "stale-txn"})

    txn_service = MagicMock()
    txn_service.list_transactions.return_value = [
        {"_id": "t1", "attachments": [{"fileId": 101, "name": "a.pdf"}]},
        {"_id": "t2", "attachments": [{"fileId": 102, "name": "b.pdf"}]},
    ]
    service = BatchVerificationService(settings=settings, transaction_service=txn_service)
    try:
        result = service.run(
            BatchVerifyRequest(
                companyId="6361fd27d71ad63f622706f0",
                modifiedDate="2026-03-31T18:30:00.000Z",
                periodId=79,
                force=True,
            )
        )
        assert result.mode == "queue"
        assert result.queued == 2
        assert "purged=1" in result.message
        assert all_done.wait(timeout=5.0)
        assert processed_ids == ["t1", "t2"]
        # Wait briefly for batch_job_tracker to record final item
        import time
        for _ in range(20):
            job = batch_job_tracker.get_job(result.batch_job_id)
            if job and job["status"] == "COMPLETED":
                break
            time.sleep(0.05)
        job = batch_job_tracker.get_job(result.batch_job_id)
        assert job["status"] == "COMPLETED"
        assert job["completed"] == 2
    finally:
        mgr.stop()
