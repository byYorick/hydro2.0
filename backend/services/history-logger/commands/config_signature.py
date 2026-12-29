"""Подпись NodeConfig по точным байтам опубликованного JSON без поля sig.

Узел проверяет HMAC тех же байт, которые пришли по MQTT, после удаления
хвостового поля sig. Повторная канонизация JSON на узле не нужна.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any


def config_signing_bytes(config: dict[str, Any]) -> bytes:
    body = {key: value for key, value in config.items() if key != "sig"}
    # Те же параметры, что у publish_config_mqtt: иначе unicode и escaping разъедутся.
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def sign_config_payload(*, secret: str, config: dict[str, Any]) -> str:
    return hmac.new(secret.encode("utf-8"), config_signing_bytes(config), hashlib.sha256).hexdigest()


def signed_config_wire_bytes(config: dict[str, Any]) -> bytes:
    """Байты, которые publish_config_mqtt отправит после добавления sig."""
    return json.dumps(config, separators=(",", ":")).encode("utf-8")
