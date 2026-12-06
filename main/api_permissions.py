"""JSON responses backed by the shared workspace authorization policy."""

from .access_control import workspace_required


def api_workspace_required(permission=None, require_outlet=True, require_subscription=True):
    return workspace_required(
        permission, require_outlet=require_outlet,
        require_subscription=require_subscription, api=True,
    )
