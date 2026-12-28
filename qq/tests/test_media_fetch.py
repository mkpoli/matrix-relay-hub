"""Matrix media the homeserver does not have ready yet is asked for again."""
import asyncio

import aiohttp
import pytest

from qq_bridge import relay as relay_module
from qq_bridge.matrix import MatrixError
from qq_bridge.relay import MEDIA_FETCH_PAUSES, Relay


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    slept = []

    async def sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(relay_module.asyncio, "sleep", sleep)
    return slept


def fetch(answers):
    class Matrix:
        async def download(self, url, max_bytes=None):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    relay = Relay.__new__(Relay)
    relay.matrix = Matrix()
    return asyncio.run(relay._fetch_media("mxc://x/y"))


@pytest.mark.parametrize("fault", [MatrixError(404, ""), MatrixError(502, ""), aiohttp.ClientConnectionError(), aiohttp.ClientPayloadError()])
def test_a_passing_fault_is_asked_again(pauses, fault):
    assert fetch([fault, fault, b"data"]) == b"data"
    assert pauses == list(MEDIA_FETCH_PAUSES[:2])


def test_media_that_never_comes_ends_with_the_error(pauses):
    with pytest.raises(MatrixError):
        fetch([MatrixError(404, "")] * 4)
    assert pauses == list(MEDIA_FETCH_PAUSES)


def test_a_refusal_is_final(pauses):
    with pytest.raises(MatrixError):
        fetch([MatrixError(403, ""), b"data"])
    assert pauses == []
