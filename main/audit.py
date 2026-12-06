import json
import logging

from django.db import transaction


logger = logging.getLogger("main.audit")


def record_audit(action, organisation_id, actor_id, object_id):
    event = json.dumps({
        "action": action,
        "organisation_id": organisation_id,
        "actor_id": actor_id,
        "object_id": str(object_id),
    })
    transaction.on_commit(lambda: logger.info(event))
