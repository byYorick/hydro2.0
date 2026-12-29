"""Python и C должны считать одну и ту же строку и HMAC NodeConfig."""

from __future__ import annotations

import json
from pathlib import Path

from commands.config_signature import config_signature_payload, sign_node_config

VECTORS = Path(__file__).resolve().parents[3] / "firmware/tests/host/config_signature_vectors.json"


def test_shared_vector_matches_python_signer() -> None:
    data = json.loads(VECTORS.read_text())
    payload = config_signature_payload(
        node_id=data["node_id"],
        version=data["version"],
        ts=data["ts"],
    )
    assert payload == data["payload"]
    assert (
        sign_node_config(
            secret=data["secret"],
            node_id=data["node_id"],
            version=data["version"],
            ts=data["ts"],
        )
        == data["sig"]
    )
