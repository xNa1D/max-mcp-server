"""Несколько процессов на один профиль: подключение по вызову, простой, передача, общий лимит."""

from __future__ import annotations

import asyncio

import pytest

from max_mcp_server.adapter import pymax_adapter as pa
from max_mcp_server.errors import NotLoggedIn, ProfileLocked, RateLimited
from max_mcp_server.security.ratelimit import SharedSendLimiter, parse_send_limit
from max_mcp_server.session.store import ProfileLock
from tests.fakes.fake_pymax import FakePymaxClient
from tests.test_pymax_adapter import _with_session


@pytest.fixture
def two(settings, monkeypatch):
    _with_session(settings)
    monkeypatch.setattr(pa, "build_client", lambda *a, **k: FakePymaxClient())
    monkeypatch.setattr(pa, "IDLE_POLL", 0.01)
    monkeypatch.setattr(pa, "LOCK_POLL", 0.01)
    monkeypatch.setattr(pa, "HANDOFF_IDLE", 0.05)
    monkeypatch.setattr(pa, "LOCK_WAIT", 1.0)
    return pa.PyMaxAdapter(settings), pa.PyMaxAdapter(settings)


async def test_connects_on_first_call_and_hands_over(two):
    a, b = two
    try:
        assert a.state == "idle"
        assert (await a.me()).id == 1
        assert (await b.me()).id == 1  # a простаивает и уступает
        assert a.state == "idle" and b.state == "ready"
        assert (await a.me()).id == 1  # и обратно
        assert b.state == "idle"
    finally:
        await a.stop()
        await b.stop()


async def test_busy_holder_is_not_interrupted(two, monkeypatch):
    a, b = two
    monkeypatch.setattr(pa, "LOCK_WAIT", 0.2)
    try:
        async with a.active():
            with pytest.raises(ProfileLocked, match="вход выполнять не нужно"):
                await b.me()
            assert a.state == "ready"
        assert (await b.me()).id == 1
    finally:
        await a.stop()
        await b.stop()


async def test_idle_release_marks_event_gap(two):
    a, _ = two
    a.settings = a.settings.model_copy(update={"idle_release": 0.05})
    try:
        await a.me()
        cursor = a.events().last_seq
        await asyncio.sleep(0.2)
        assert a.state == "idle"
        assert not ProfileLock(a.settings.state_path).busy()
        assert (await a.events().wait(cursor, timeout=0)).gap
    finally:
        await a.stop()


async def test_zero_keeps_profile(two, monkeypatch):
    a, b = two
    a.settings = a.settings.model_copy(update={"idle_release": 0.0})
    monkeypatch.setattr(pa, "LOCK_WAIT", 0.2)
    try:
        await a.me()
        with pytest.raises(ProfileLocked):
            await b.me()
        assert a.state == "ready"
    finally:
        await a.stop()
        await b.stop()


async def test_parallel_calls_open_one_connection(two, monkeypatch):
    a, _ = two
    made = []
    monkeypatch.setattr(pa, "build_client", lambda *x, **k: made.append(1) or FakePymaxClient())
    try:
        await asyncio.gather(*(a.me() for _ in range(5)))
        assert len(made) == 1
    finally:
        await a.stop()


async def test_no_restart_after_stop(two):
    a, _ = two
    await a.me()
    await a.stop()
    with pytest.raises(NotLoggedIn, match="останавливается"):
        await a.me()


def test_send_limit_shared_between_processes(tmp_path):
    t = [1000.0]
    d = tmp_path / "st"
    a, b = (SharedSendLimiter(parse_send_limit("2/min"), d, clock=lambda: t[0]) for _ in range(2))
    a.check()
    b.check()
    with pytest.raises(RateLimited):
        a.check()
    b.release()  # возвращает только свой слот
    b.release()
    a.check()
    with pytest.raises(RateLimited):
        b.check()
    t[0] += 60
    b.check(2)
    assert (d / "sends.json").stat().st_mode & 0o077 == 0
