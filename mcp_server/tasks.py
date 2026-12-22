"""Scheduled maintenance for the MCP server."""
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from mcp_server import uploads
from mcp_server.models import McpRequestLog


@shared_task
def prune_mcp_request_logs() -> int:
    """Delete MCP request logs older than McpRequestLog.RETENTION_DAYS."""
    cutoff = timezone.now() - timedelta(days=McpRequestLog.RETENTION_DAYS)
    deleted, _ = McpRequestLog.objects.filter(created_at__lt=cutoff).delete()
    return deleted


@shared_task
def delete_expired_theme_uploads() -> int:
    """Delete theme files that were uploaded, or were going to be, and never saved."""
    return uploads.delete_expired()
