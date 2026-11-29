"""Two embedding and two language-model endpoints that record every request they receive.

Used to prove where a team's text goes. The endpoints stand in for services on other hosts: they share a
model name and settings but are different destinations with different keys, which is the shape the
isolation rules have to hold for.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import httpx

from ragcentre.providers.embedders.builtin_hash import hash_embed
from ragcentre.testing.fakes import FakeServices

EMBEDDER_HOSTS = ("ea.test", "eb.test")
LLM_HOSTS = ("la.test", "lb.test")


@dataclass(frozen=True)
class Seen:
    path: str
    authorization: str | None
    body: dict[str, Any]

    @property
    def texts(self) -> list[str]:
        """Every string the request carries: embedding inputs, or chat message contents."""
        if "input" in self.body:
            return [str(t) for t in self.body["input"]]
        return [str(m["content"]) for m in self.body.get("messages", [])]


class CaptureServices(FakeServices):
    """``FakeServices`` plus hosts that log what they are sent. Vectors are salted with the host, so a vector
    that came from one endpoint cannot be mistaken for one from another."""

    def __init__(self) -> None:
        super().__init__()
        self.log: dict[str, list[Seen]] = defaultdict(list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host not in EMBEDDER_HOSTS + LLM_HOSTS:
            return super().handle(request)
        body = json.loads(request.content)
        with self.lock:
            self.log[host].append(Seen(request.url.path, request.headers.get("authorization"), body))
        if request.url.path.endswith("/embeddings"):
            dim = body.get("dimensions") or self.embed_dim
            data = [
                {"object": "embedding", "index": i, "embedding": hash_embed(f"{host}|{text}", dim)}
                for i, text in enumerate(body["input"])
            ]
            return httpx.Response(200, json={"object": "list", "data": data, "model": body["model"]})
        return self._llm_chat_completions(request)

    def seen(self, host: str) -> list[Seen]:
        with self.lock:
            return list(self.log[host])

    def texts(self, host: str) -> list[str]:
        return [t for s in self.seen(host) for t in s.texts]

    def requests_to(self, host: str) -> int:
        return len(self.seen(host))
