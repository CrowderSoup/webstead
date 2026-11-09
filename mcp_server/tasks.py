"""Scheduled maintenance for the MCP audit log."""
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from mcp_server.models import McpRequestLog


@shared_task
def prune_mcp_request_logs() -> int:
    """Delete MCP request logs older than McpRequestLog.RETENTION_DAYS."""
    cutoff = timezone.now() - timedelta(days=McpRequestLog.RETENTION_DAYS)
    deleted, _ = McpRequestLog.objects.filter(created_at__lt=cutoff).delete()
    return deleted
