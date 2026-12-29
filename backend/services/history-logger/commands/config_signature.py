"""Каноническая подпись NodeConfig. Строка должна совпадать с firmware config_signature.c."""

from __future__ import annotations

import hashlib
import hmac


def config_signature_payload(*, node_id: str, version: int, ts: int) -> str:
    return f"{node_id}|{int(version)}|{int(ts)}"


def sign_node_config(*, secret: str, node_id: str, version: int, ts: int) -> str:
    payload = config_signature_payload(node_id=node_id, version=version, ts=ts)
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
