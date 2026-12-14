"""
Lightweight asyncio SSE (Server-Sent Events) pub/sub hub for instant notifications
to shop dashboards and customer order tracking pages.
"""
import asyncio
import json
from collections import defaultdict
from typing import Any


class SSEHub:
    def __init__(self):
        self._shop_queues: dict[int, set[asyncio.Queue]] = defaultdict(set)
        self._order_queues: dict[str, set[asyncio.Queue]] = defaultdict(set)

    def subscribe_shop(self, shop_id: int) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._shop_queues[shop_id].add(q)
        return q

    def unsubscribe_shop(self, shop_id: int, q: asyncio.Queue):
        self._shop_queues[shop_id].discard(q)

    def subscribe_order(self, order_number: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._order_queues[order_number].add(q)
        return q

    def unsubscribe_order(self, order_number: str, q: asyncio.Queue):
        self._order_queues[order_number].discard(q)

    async def publish_shop(self, shop_id: int, event_type: str, data: Any):
        payload = json.dumps({"type": event_type, "data": data}, ensure_ascii=False)
        for q in list(self._shop_queues.get(shop_id, [])):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def publish_order(self, order_number: str, event_type: str, data: Any):
        payload = json.dumps({"type": event_type, "data": data}, ensure_ascii=False)
        for q in list(self._order_queues.get(order_number, [])):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass


sse_hub = SSEHub()
