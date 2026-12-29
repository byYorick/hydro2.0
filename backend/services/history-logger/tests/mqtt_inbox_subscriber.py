"""Disposable T13 subscriber. The parent test kills this process at a named barrier."""

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from common import db
from common.mqtt import AsyncMqttClient
from handlers import inbox


async def run(point, topic):
    if (os.environ.get("APP_ENV"), os.environ.get("PG_DB"), os.environ.get("MQTT_HOST")) != (
        "testing", "hydro_test", "127.0.0.1",
    ):
        raise RuntimeError("T13 requires the isolated test broker and hydro_test")

    transaction = db.transaction
    inbox.deliver_response = AsyncMock()  # No Laravel or hardware calls. Keep the durable status row.

    async def barrier(name):
        if point == name:
            print("BARRIER", name, flush=True)
            await asyncio.Event().wait()

    @asynccontextmanager
    async def interrupted():
        async with transaction() as conn:
            yield conn
            await barrier("before_commit")
        await barrier("after_commit")

    db.transaction = interrupted
    mqtt = AsyncMqttClient(manual_ack=True)
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    mqtt._client._client.on_subscribe = lambda *_: loop.call_soon_threadsafe(ready.set)
    await mqtt.subscribe(topic, inbox.receive, qos=1, ack_after_handler=True, start=False)
    await mqtt.start()
    await ready.wait()
    print("READY", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(run(*sys.argv[1:]))
