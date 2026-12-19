from __future__ import annotations

import logging
import socket
from typing import Optional

import pika
from pika.adapters.blocking_connection import BlockingChannel, BlockingConnection
from pika.exceptions import ChannelClosedByBroker

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


def build_connection_parameters(settings: Optional[Settings] = None) -> pika.ConnectionParameters:
    cfg = settings or get_settings()
    credentials = pika.PlainCredentials(cfg.rabbitmq_username, cfg.rabbitmq_password)
    return pika.ConnectionParameters(
        host=cfg.rabbitmq_host,
        port=cfg.rabbitmq_port,
        virtual_host=cfg.rabbitmq_virtual_host,
        credentials=credentials,
        # OCR can take several minutes; low heartbeat causes ConnectionReset mid-job
        heartbeat=600,
        blocked_connection_timeout=600,
        connection_attempts=3,
        retry_delay=2,
    )


def connect(settings: Optional[Settings] = None) -> BlockingConnection:
    params = build_connection_parameters(settings)
    logger.info(
        "Connecting RabbitMQ %s:%s vhost=%s",
        params.host,
        params.port,
        params.virtual_host,
    )
    return pika.BlockingConnection(params)


def declare_topology(
    channel: BlockingChannel,
    settings: Optional[Settings] = None,
) -> str:
    """
    Mirror .NET consumer topology:

      QueueDeclare(main, durable, args: x-dead-letter-exchange + routing-key)
      ExchangeDeclare(DLX, Direct)
      QueueDeclare(failed)
      QueueBind(failed, DLX, failedRoutingKey)
    """
    cfg = settings or get_settings()
    queue = cfg.rabbitmq_queue_verify
    failed_queue = cfg.rabbitmq_queue_failed
    dlx = cfg.rabbitmq_dead_exchange

    # Dead-letter exchange + failed queue (like FailedInsertTxQueue)
    channel.exchange_declare(exchange=dlx, exchange_type="direct", durable=True)
    channel.queue_declare(
        queue=failed_queue,
        durable=True,
        exclusive=False,
        auto_delete=False,
        arguments=None,
    )
    channel.queue_bind(queue=failed_queue, exchange=dlx, routing_key=failed_queue)

    arguments = {
        "x-dead-letter-exchange": dlx,
        "x-dead-letter-routing-key": failed_queue,
    }
    try:
        channel.queue_declare(
            queue=queue,
            durable=True,
            exclusive=False,
            auto_delete=False,
            arguments=arguments,
        )
    except ChannelClosedByBroker as exc:
        # Queue already exists without DLX args — RabbitMQ rejects redeclare
        logger.error(
            "Queue %s exists with different args (need DLX). "
            "Delete it in RabbitMQ management (vhost=%s) then restart. Error: %s",
            queue,
            cfg.rabbitmq_virtual_host,
            exc,
        )
        raise

    logger.info(
        "RabbitMQ topology ready queue=%s failed=%s dlx=%s",
        queue,
        failed_queue,
        dlx,
    )
    return queue


def declare_verify_queue(
    channel: BlockingChannel,
    settings: Optional[Settings] = None,
) -> str:
    """Backward-compatible alias."""
    return declare_topology(channel, settings)


def get_queue_message_count(settings: Optional[Settings] = None) -> int:
    """Ready messages on main verify queue. Returns 0 if unreachable."""
    cfg = settings or get_settings()
    try:
        connection = connect(cfg)
        try:
            channel = connection.channel()
            result = channel.queue_declare(
                queue=cfg.rabbitmq_queue_verify,
                durable=True,
                exclusive=False,
                auto_delete=False,
                arguments={
                    "x-dead-letter-exchange": cfg.rabbitmq_dead_exchange,
                    "x-dead-letter-routing-key": cfg.rabbitmq_queue_failed,
                },
            )
            return int(result.method.message_count or 0)
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read RabbitMQ queue depth: %s", exc)
        return 0


def get_failed_queue_message_count(settings: Optional[Settings] = None) -> int:
    cfg = settings or get_settings()
    try:
        connection = connect(cfg)
        try:
            channel = connection.channel()
            result = channel.queue_declare(
                queue=cfg.rabbitmq_queue_failed,
                durable=True,
                exclusive=False,
                auto_delete=False,
            )
            return int(result.method.message_count or 0)
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read failed queue depth: %s", exc)
        return 0


def format_amqp_error(exc: BaseException) -> str:
    """pika's AMQPConnectionError often has str(exc) == ''; include class + cause/args."""
    parts = [type(exc).__name__]
    text = str(exc).strip()
    if text:
        parts.append(text)
    elif exc.args:
        parts.append(repr(exc.args))
    cause = exc.__cause__ or exc.__context__
    if cause is not None and cause is not exc:
        parts.append(f"caused by {type(cause).__name__}: {cause}")
    return ": ".join(parts[:2]) + (f" ({parts[2]})" if len(parts) > 2 else "")


def check_rabbitmq_health(settings: Optional[Settings] = None) -> dict:
    """Test TCP + AMQP connectivity and topology without side effects on existing messages."""
    cfg = settings or get_settings()
    info = {
        "enabled": bool(cfg.batch_use_rabbitmq),
        "connected": False,
        "tcpReachable": False,
        "host": cfg.rabbitmq_host,
        "port": cfg.rabbitmq_port,
        "virtualHost": cfg.rabbitmq_virtual_host,
        "queueVerify": cfg.rabbitmq_queue_verify,
        "queueFailed": cfg.rabbitmq_queue_failed,
        "deadExchange": cfg.rabbitmq_dead_exchange,
        "configuredWorkers": cfg.rabbitmq_worker_count if cfg.batch_use_rabbitmq else 0,
        "readyMessages": 0,
        "failedMessages": 0,
        "error": None,
    }
    if not cfg.batch_use_rabbitmq:
        info["error"] = "BATCH_USE_RABBITMQ is false in environment/.env"
        return info
    try:
        with socket.create_connection((cfg.rabbitmq_host, int(cfg.rabbitmq_port)), timeout=5):
            info["tcpReachable"] = True
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"TCP {cfg.rabbitmq_host}:{cfg.rabbitmq_port} unreachable — {format_amqp_error(exc)}"
        return info
    try:
        connection = connect(cfg)
        try:
            channel = connection.channel()
            declare_topology(channel, cfg)
            verify_res = channel.queue_declare(
                queue=cfg.rabbitmq_queue_verify,
                durable=True,
                exclusive=False,
                auto_delete=False,
                arguments={
                    "x-dead-letter-exchange": cfg.rabbitmq_dead_exchange,
                    "x-dead-letter-routing-key": cfg.rabbitmq_queue_failed,
                },
            )
            failed_res = channel.queue_declare(
                queue=cfg.rabbitmq_queue_failed,
                durable=True,
                exclusive=False,
                auto_delete=False,
            )
            info["connected"] = True
            info["readyMessages"] = int(verify_res.method.message_count or 0)
            info["failedMessages"] = int(failed_res.method.message_count or 0)
        finally:
            connection.close()
    except Exception as exc:  # noqa: BLE001
        info["error"] = format_amqp_error(exc)
    return info
