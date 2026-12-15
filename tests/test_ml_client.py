"""app/adapters/ml_client.py — persistent websocket to vitals_ml (T001 I2, design item 6).

Contracts: vitals_ml/CONTRACT.md v1, docs/api/websockets.md §3, design round 2 §A.3-5 / §B,
reviewer R1 (403 at handshake), rec. B (timeout cleans dict + FIFO), I2 Pre-Handoff fixes 1-3
and the baseline race (item 5), D21 (set_baseline during handshake -> reason "disconnected").

Every test runs one asyncio.run(...) scenario against the scriptable fake server in
tests/fake_ml.py (127.0.0.1, ephemeral port). Timeouts / backoff are shrunk so the module
stays fast; waits are on server events or polled conditions with a deadline, never bare sleeps.
Private attributes `_pending` / `_fifo` are read (never written) to check that no request is
left behind: they are the client's only pending-request state.
"""

import asyncio
import contextlib
import gc
import logging
import re
import time

import pytest
from fake_ml import closed_port_url, eventually
from fastapi.testclient import TestClient

from app.adapters import ml_client as mlc
from app.adapters.contextual import NoopContextual
from app.adapters.ml_client import MAX_SESSIONS_ERROR, MLOutcome, WsMLClient
from app.config import Settings
from app.logging_setup import configure_logging
from app.main import MLPlaceholder, create_app

BASELINE = {"hr": 65.0, "spo2": 98.0, "sbp": 112.0, "resp": 14.0, "temp": 37.7}
VITALS = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}
TOKEN = "tok-S3cr3t-x9Q2"  # noqa: S105 - test secret
WRONG_TOKEN = "wrong"  # noqa: S105 - test secret
MSG_ID = re.compile(r"^[0-9a-f]{32}$")
BACKOFF_START = 0.02


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch):
    monkeypatch.setattr(mlc, "BACKOFF_START_S", BACKOFF_START)


@pytest.fixture(autouse=True)
def _ml_logs(caplog):
    caplog.set_level(logging.INFO)
    yield
    bad = [
        r for r in caplog.records
        if (r.name == "asyncio" and r.levelno >= logging.ERROR) or r.getMessage() == "ml_client_error"
    ]
    assert not bad, [r.getMessage() for r in bad]


async def _guarded(coro):
    async with asyncio.timeout(20):  # safety net; no extra task (the task-leak checks rely on it)
        return await coro


def run(coro):
    return asyncio.run(_guarded(coro))


def events(caplog, name):
    return [r for r in caplog.records if r.getMessage() == name]


def fields(record) -> dict:
    return getattr(record, "fields", None) or {}


def provider_of(store: dict):
    """Baseline provider reading a mutable store at call time (like repo.list_baselines)."""

    async def provider():
        return list(store.items())

    return provider


def new_client(url: str, **kwargs) -> WsMLClient:
    params = {"timeout_s": 0.3, "ping_interval_s": 60.0, "reconnect_max_s": 0.1}
    params.update(kwargs)
    return WsMLClient(url, **params)


@contextlib.asynccontextmanager
async def running(url: str, *, wait_connected: bool = True, **kwargs):
    client = new_client(url, **kwargs)
    await client.start()
    try:
        if wait_connected:
            await eventually(lambda: client.connected)
        yield client
    finally:
        await client.stop()


def assert_nothing_pending(client: WsMLClient) -> None:
    assert client._pending == {}
    assert len(client._fifo) == 0


# ------------------------------------------------------------------ unreachable / start
def test_start_does_not_block_when_unreachable(caplog):
    async def scenario():
        client = new_client(closed_port_url())
        loop = asyncio.get_running_loop()
        started = loop.time()
        await client.start()
        assert loop.time() - started < 0.2
        try:
            assert client.connected is False
            assert client.model_version is None
            out = await client.send_reading("A-01", 1.0, VITALS)
            assert out == MLOutcome(None, "disconnected")
            assert out.available is False
            assert (await client.set_baseline("A-01", BASELINE)) == MLOutcome(None, "disconnected")
            assert (await client.reset("A-01")) == MLOutcome(None, "disconnected")
            await eventually(lambda: len(events(caplog, "ml_connect_failed")) >= 2)
            assert client.connected is False
            assert_nothing_pending(client)
        finally:
            await client.stop()

    run(scenario())


def test_stop_without_start_and_twice_is_safe():
    async def scenario():
        client = new_client(closed_port_url())
        await client.stop()
        await client.start()
        await client.stop()
        await client.stop()
        assert client.connected is False

    run(scenario())


def test_start_is_idempotent(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            client = new_client(fake.url)
            await client.start()
            await client.start()
            try:
                await eventually(lambda: client.connected)
                assert (await client.send_reading("A-01", 1.0, VITALS)).available
                assert len(fake.connections) == 1
            finally:
                await client.stop()

    run(scenario())


def test_ml_outcome_available():
    assert MLOutcome({"type": "pong"}).available is True
    assert MLOutcome({"type": "pong"}).reason is None
    assert MLOutcome(None, "timeout").available is False


# ------------------------------------------------------------------ handshake
def test_handshake_order_ping_then_baselines_then_connected(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            store = {"A-01": BASELINE, "A-02": {"hr": 70, "spo2": 97, "sbp": 120, "resp": 15, "temp": 37}}
            client = new_client(fake.url, baseline_provider=provider_of(store))
            connected_when_seen: list[tuple[str, bool]] = []

            def observe(msg):
                connected_when_seen.append((msg["type"], client.connected))
                return fake.default_reply(msg)

            fake.scripts["ping"] = observe
            fake.scripts["set_baseline"] = observe
            await client.start()
            try:
                await eventually(lambda: client.connected)
                assert fake.last.types() == ["ping", "set_baseline", "set_baseline"]
                assert connected_when_seen == [
                    ("ping", False), ("set_baseline", False), ("set_baseline", False),
                ]
                assert client.model_version == "gru_v1"

                ping = fake.messages("ping")[0]
                assert set(ping) == {"type", "msg_id"}
                assert MSG_ID.match(ping["msg_id"])

                b1, b2 = fake.messages("set_baseline")
                assert set(b1) == {"type", "msg_id", "astronaut_id", "baseline"}
                assert (b1["astronaut_id"], b1["baseline"]) == ("A-01", BASELINE)
                assert b2["astronaut_id"] == "A-02"
                assert b2["baseline"] == {"hr": 70.0, "spo2": 97.0, "sbp": 120.0, "resp": 15.0, "temp": 37.0}
                assert all(isinstance(v, float) for v in b2["baseline"].values())
                assert MSG_ID.match(b1["msg_id"]) and b1["msg_id"] != b2["msg_id"]

                connected = events(caplog, "ml_connected")
                assert len(connected) == 1
                assert fields(connected[0])["model_version"] == "gru_v1"
            finally:
                await client.stop()

    run(scenario())


def test_not_connected_while_pong_pending(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("ping")
            async with running(fake.url, wait_connected=False, timeout_s=2.0) as client:
                await fake.wait_messages("ping")
                assert client.connected is False
                assert (await client.send_reading("A-01", 1.0, VITALS)) == MLOutcome(None, "disconnected")
                await fake.send({"type": "pong", "msg_id": fake.messages("ping")[0]["msg_id"],
                                 "model_version": "gru_v9"})
                await eventually(lambda: client.connected)
                assert client.model_version == "gru_v9"

    run(scenario())


def test_no_pong_after_connect_never_connects(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.scripts["ping"] = lambda m: {"type": "error", "msg_id": m["msg_id"], "error": "nope"}
            async with running(fake.url, wait_connected=False) as client:
                await fake.wait_connections(3)
                assert client.connected is False
                assert all(c.types() == ["ping"] for c in fake.connections[:2])
                await eventually(lambda: len(events(caplog, "ml_connect_failed")) >= 2)
            assert not events(caplog, "ml_connected")

    run(scenario())


def test_pong_without_model_version_keeps_none(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            fake.scripts["ping"] = lambda m: {"type": "pong", "msg_id": m["msg_id"]}
            async with running(fake.url) as client:
                assert client.model_version is None

    run(scenario())


@pytest.mark.parametrize("token", [TOKEN, ""])
def test_token_header_only_when_set(fake_ml, token):
    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url, token=token):
                pass
            handshake = fake.handshakes[0]
            assert handshake.path == "/ws"
            if token:
                assert handshake.headers["x-ml-token"] == token
            else:
                assert "x-ml-token" not in handshake.headers

    run(scenario())


def test_from_settings(fake_ml, db_path):
    async def scenario():
        async with fake_ml() as fake:
            settings = Settings(db_path=db_path, ml_url=fake.url, ml_token=TOKEN, ml_timeout_s=0.3,
                                ml_ping_interval_s=60.0, ml_reconnect_max_s=0.1)
            client = WsMLClient.from_settings(settings, baseline_provider=provider_of({"A-01": BASELINE}))
            await client.start()
            try:
                await eventually(lambda: client.connected)
                assert fake.handshakes[0].headers["x-ml-token"] == TOKEN
                assert fake.messages("set_baseline", "A-01")
            finally:
                await client.stop()

    run(scenario())


def test_baseline_provider_failure_still_connects(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:

            async def broken():
                raise RuntimeError("db down")

            async with running(fake.url, baseline_provider=broken):
                assert fake.last.types() == ["ping"]
            assert events(caplog, "ml_baselines_load_failed")

    run(scenario())


def test_baseline_resend_error_reply_still_connects(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.scripts["set_baseline"] = lambda m: {"type": "error", "msg_id": m["msg_id"], "error": "bad"}
            async with running(fake.url, baseline_provider=provider_of({"A-01": BASELINE})):
                pass
            failed = events(caplog, "ml_baseline_resend_failed")
            assert failed and fields(failed[0])["astronaut_id"] == "A-01"

    run(scenario())


# ------------------------------------------------------------------ 403 / rejected handshake (R1)
def test_403_logs_auth_failed_stays_safe_and_retries(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.reject_status = 403
            async with running(fake.url, wait_connected=False, token=WRONG_TOKEN) as client:
                await fake.wait_for(lambda: len(fake.handshakes) >= 3)
                assert client.connected is False
                assert fake.connections == []
                assert all(h.headers.get("x-ml-token") == WRONG_TOKEN for h in fake.handshakes)
                assert (await client.send_reading("A-01", 1.0, VITALS)) == MLOutcome(None, "disconnected")
                await eventually(lambda: len(events(caplog, "ml_auth_failed")) >= 2)
                record = events(caplog, "ml_auth_failed")[0]
                assert record.levelno == logging.WARNING
                assert fields(record)["status"] == 403
                assert not events(caplog, "ml_connected")

                fake.reject_status = None  # token fixed on the ML side -> the retry connects
                await eventually(lambda: client.connected)
                assert (await client.send_reading("A-01", 1.0, VITALS)).available

    run(scenario())


def test_non_403_rejection_is_connect_failed(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.reject_status = 500
            async with running(fake.url, wait_connected=False) as client:
                await fake.wait_for(lambda: len(fake.handshakes) >= 2)
                await eventually(lambda: len(events(caplog, "ml_connect_failed")) >= 1)
                assert client.connected is False
            assert not events(caplog, "ml_auth_failed")

    run(scenario())


# ------------------------------------------------------------------ requests and replies
def test_reading_message_format_and_reply(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url) as client:
                out = await client.send_reading(
                    "A-01", 1731672000, {"hr": 72, "spo2": None, "sbp": 118, "rr": 3}
                )
                (msg,) = fake.messages("reading")
                assert set(msg) == {"type", "msg_id", "astronaut_id", "timestamp", "vitals"}
                assert MSG_ID.match(msg["msg_id"])
                assert msg["astronaut_id"] == "A-01"
                assert msg["timestamp"] == 1731672000.0 and isinstance(msg["timestamp"], float)
                assert msg["vitals"] == {"hr": 72, "sbp": 118}  # non-null known vitals only
                assert out.available and out.reason is None
                assert out.reply == {"type": "warming_up", "msg_id": msg["msg_id"], "astronaut_id": "A-01",
                                     "timestamp": 1731672000.0}
                assert_nothing_pending(client)

    run(scenario())


def test_msg_ids_are_unique(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url) as client:
                for i in range(5):
                    await client.send_reading("A-01", float(i + 1), VITALS)
                ids = [m["msg_id"] for m in fake.received]
                assert len(ids) == len(set(ids))

    run(scenario())


def test_set_baseline_and_reset_when_connected(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url) as client:
                out = await client.set_baseline("A-03", BASELINE)
                assert out.reply["type"] == "ack" and out.reply["astronaut_id"] == "A-03"
                (msg,) = fake.messages("set_baseline", "A-03")
                assert msg["baseline"] == BASELINE
                out = await client.reset("A-03")
                assert out.reply["type"] == "ack"
                (msg,) = fake.messages("reset")
                assert set(msg) == {"type", "msg_id", "astronaut_id"}

    run(scenario())


def test_replies_matched_by_msg_id_out_of_order(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            async with running(fake.url, timeout_s=2.0) as client:
                t1 = asyncio.create_task(client.send_reading("A-01", 1.0, VITALS))
                await fake.wait_messages("reading", 1)
                t2 = asyncio.create_task(client.send_reading("A-02", 2.0, VITALS))
                m1, m2 = await fake.wait_messages("reading", 2)
                assert (m1["astronaut_id"], m2["astronaut_id"]) == ("A-01", "A-02")

                await fake.send({"type": "skipped", "msg_id": m2["msg_id"], "astronaut_id": "A-02"})
                o2 = await asyncio.wait_for(t2, 1.0)
                assert not t1.done()
                await fake.send({"type": "warming_up", "msg_id": m1["msg_id"], "astronaut_id": "A-01"})
                o1 = await asyncio.wait_for(t1, 1.0)

                assert o1.reply == {"type": "warming_up", "msg_id": m1["msg_id"], "astronaut_id": "A-01"}
                assert o2.reply == {"type": "skipped", "msg_id": m2["msg_id"], "astronaut_id": "A-02"}
                assert_nothing_pending(client)

    run(scenario())


def test_null_msg_id_error_resolves_oldest_pending(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            async with running(fake.url, timeout_s=2.0) as client:
                t1 = asyncio.create_task(client.send_reading("A-01", 1.0, VITALS))
                await fake.wait_messages("reading", 1)
                t2 = asyncio.create_task(client.send_reading("A-02", 2.0, VITALS))
                _, m2 = await fake.wait_messages("reading", 2)

                error = {"type": "error", "msg_id": None, "error": "invalid JSON"}
                await fake.send(error)
                o1 = await asyncio.wait_for(t1, 1.0)
                assert o1.reply == error
                assert not t2.done()

                await fake.send({"type": "warming_up", "msg_id": m2["msg_id"]})
                o2 = await asyncio.wait_for(t2, 1.0)
                assert o2.reply["msg_id"] == m2["msg_id"]
                assert_nothing_pending(client)

    run(scenario())


def test_null_msg_id_reply_without_pending_is_dropped(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url) as client:
                await fake.send({"type": "error", "msg_id": None, "error": "too large"})
                await eventually(lambda: any(fields(r).get("msg_id", "x") is None
                                             for r in events(caplog, "ml_reply_unmatched")))
                assert client.connected
                assert (await client.send_reading("A-01", 1.0, VITALS)).available

    run(scenario())


@pytest.mark.parametrize("bad_id", ["not-a-pending-id", 42, ""])
def test_unknown_msg_id_is_logged_and_dropped(fake_ml, caplog, bad_id):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            async with running(fake.url, timeout_s=2.0) as client:
                task = asyncio.create_task(client.send_reading("A-01", 1.0, VITALS))
                (msg,) = await fake.wait_messages("reading")
                await fake.send({"type": "warming_up", "msg_id": bad_id})
                await eventually(lambda: any(fields(r).get("msg_id") == bad_id
                                             for r in events(caplog, "ml_reply_unmatched")))
                assert not task.done()
                await fake.send({"type": "warming_up", "msg_id": msg["msg_id"]})
                out = await asyncio.wait_for(task, 1.0)
                assert out.reply["msg_id"] == msg["msg_id"]
                assert_nothing_pending(client)

    run(scenario())


@pytest.mark.parametrize(("frame", "event"), [("not json", "ml_reply_invalid_json"),
                                              ("[1, 2]", "ml_reply_not_object")])
def test_invalid_reply_frames_are_ignored(fake_ml, caplog, frame, event):
    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url) as client:
                await fake.send(frame)
                await eventually(lambda: events(caplog, event))
                assert client.connected
                assert (await client.send_reading("A-01", 1.0, VITALS)).available

    run(scenario())


def test_max_sessions_warned_once_per_astronaut(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.scripts["reading"] = lambda m: {
                "type": "error", "msg_id": m["msg_id"], "error": MAX_SESSIONS_ERROR,
            }
            async with running(fake.url) as client:
                outcomes = [
                    await client.send_reading(astronaut, 1.0, VITALS)
                    for astronaut in ("A-01", "A-01", "A-02", "A-01", "A-02")
                ]
                assert all(o.available and o.reply["type"] == "error" for o in outcomes)
                assert all(o.reply["error"] == "max sessions reached" for o in outcomes)
                assert client.connected
            warned = events(caplog, "ml_max_sessions")
            assert [fields(r)["astronaut_id"] for r in warned] == ["A-01", "A-02"]
            assert all(r.levelno == logging.WARNING for r in warned)

    run(scenario())


def test_other_error_reply_is_not_max_sessions(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.scripts["reading"] = lambda m: {
                "type": "error", "msg_id": m["msg_id"], "error": "vitals: bad",
            }
            async with running(fake.url) as client:
                out = await client.send_reading("A-01", 1.0, VITALS)
                assert out.reply["type"] == "error"
            assert not events(caplog, "ml_max_sessions")

    run(scenario())


# ------------------------------------------------------------------ timeouts (rec. B)
def test_timeout_cleans_pending_and_fifo(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            async with running(fake.url, timeout_s=0.2) as client:
                out = await client.send_reading("A-01", 1.0, VITALS)
                assert out == MLOutcome(None, "timeout")
                assert_nothing_pending(client)
                assert client.connected  # one timeout does not reconnect
                assert fields(events(caplog, "ml_timeout")[0])["consecutive"] == 1

                (msg,) = fake.messages("reading")
                await fake.send({"type": "warming_up", "msg_id": msg["msg_id"]})  # late reply
                await eventually(lambda: any(fields(r).get("msg_id") == msg["msg_id"]
                                             for r in events(caplog, "ml_reply_unmatched")))
                assert_nothing_pending(client)

    run(scenario())


def test_three_consecutive_timeouts_reconnect(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            provider = provider_of({"A-01": BASELINE})
            async with running(fake.url, timeout_s=0.2, baseline_provider=provider) as client:
                for _ in range(2):
                    assert (await client.send_reading("A-01", 1.0, VITALS)).reason == "timeout"
                    assert client.connected
                assert not events(caplog, "ml_reconnect_after_timeouts")

                assert (await client.send_reading("A-01", 1.0, VITALS)).reason == "timeout"
                assert client.connected is False  # safe mode right away (deviation 6)
                assert events(caplog, "ml_reconnect_after_timeouts")

                await fake.wait_connections(2)
                await fake.wait_for(lambda: fake.connections[0].closed)
                await eventually(lambda: client.connected)
                assert fake.connections[1].types()[:2] == ["ping", "set_baseline"]
                assert_nothing_pending(client)

    run(scenario())


def test_matched_reply_resets_timeout_counter(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.scripts["reading"] = lambda m: None if m["astronaut_id"] == "SLOW" else fake.default_reply(m)
            async with running(fake.url, timeout_s=0.2) as client:
                for astronaut, expected in [("SLOW", "timeout"), ("SLOW", "timeout"), ("FAST", None),
                                            ("SLOW", "timeout"), ("SLOW", "timeout")]:
                    out = await client.send_reading(astronaut, 1.0, VITALS)
                    assert out.reason == expected
                assert client.connected
                assert len(fake.connections) == 1
                assert not events(caplog, "ml_reconnect_after_timeouts")
                assert [fields(r)["consecutive"] for r in events(caplog, "ml_timeout")] == [1, 2, 1, 2]

    run(scenario())


# ------------------------------------------------------------------ socket drop / reconnect
def test_drop_fails_pending_immediately_with_connection_lost(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            async with running(fake.url, timeout_s=3.0) as client:
                task = asyncio.create_task(client.send_reading("A-01", 1.0, VITALS))
                await fake.wait_messages("reading")
                loop = asyncio.get_running_loop()
                dropped_at = loop.time()
                await fake.drop()
                out = await asyncio.wait_for(task, 1.5)
                assert out == MLOutcome(None, "connection_lost")
                assert loop.time() - dropped_at < 1.5  # well before the 3 s timeout
                assert_nothing_pending(client)
                await eventually(lambda: events(caplog, "ml_disconnected"))

                await fake.wait_connections(2)
                await eventually(lambda: client.connected)

    run(scenario())


def test_baselines_resent_after_every_reconnect(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            store = {"A-01": BASELINE}
            async with running(fake.url, baseline_provider=provider_of(store)) as client:
                store["A-02"] = {**BASELINE, "hr": 70.0}  # stored while connected
                await fake.drop()
                await fake.wait_connections(2)
                await eventually(lambda: client.connected)
                second = fake.connections[1]
                assert second.types() == ["ping", "set_baseline", "set_baseline"]
                assert {m["astronaut_id"] for m in second.messages[1:]} == {"A-01", "A-02"}
                assert fake.connections[0].types() == ["ping", "set_baseline"]
                assert fake.connections[0].messages[1]["astronaut_id"] == "A-01"
            resent = events(caplog, "ml_baselines_resent")
            assert [fields(r)["count"] for r in resent] == [1, 2]

    run(scenario())


def test_backoff_doubles_and_is_capped(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.reject_status = 403
            async with running(fake.url, wait_connected=False, reconnect_max_s=0.08):
                await eventually(lambda: len(events(caplog, "ml_reconnect_scheduled")) >= 6)
            delays = [fields(r)["delay_s"] for r in events(caplog, "ml_reconnect_scheduled")][:6]
            assert delays == pytest.approx([0.02, 0.04, 0.08, 0.08, 0.08, 0.08])

    run(scenario())


def test_backoff_resets_after_connected_session(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.reject_status = 403
            async with running(fake.url, wait_connected=False, reconnect_max_s=0.08) as client:
                await eventually(lambda: len(events(caplog, "ml_reconnect_scheduled")) >= 3)
                fake.reject_status = None
                await eventually(lambda: client.connected)
                before = len(events(caplog, "ml_reconnect_scheduled"))
                assert fields(events(caplog, "ml_reconnect_scheduled")[-1])["delay_s"] == pytest.approx(0.08)

                fake.reject_status = 403
                await fake.drop()
                await eventually(lambda: len(events(caplog, "ml_reconnect_scheduled")) >= before + 2)
            scheduled = events(caplog, "ml_reconnect_scheduled")[before:before + 2]
            delays = [fields(r)["delay_s"] for r in scheduled]
            assert delays == pytest.approx([0.02, 0.04])

    run(scenario())


def test_heartbeat_pings_and_refreshes_model_version(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url, ping_interval_s=0.05) as client:
                assert client.model_version == "gru_v1"
                fake.model_version = "gru_v2"
                await fake.wait_for(lambda: len(fake.messages("ping")) >= 3)
                await eventually(lambda: client.model_version == "gru_v2")
                assert client.connected
                assert len(fake.connections) == 1

    run(scenario())


# ------------------------------------------------------------------ fix 1: token never logged at DEBUG
@pytest.mark.parametrize(("level", "expected"), [("DEBUG", logging.INFO), ("INFO", logging.INFO),
                                                 ("WARNING", logging.WARNING), ("ERROR", logging.ERROR)])
def test_configure_logging_pins_websockets_logger(level, expected):
    configure_logging(level)
    assert logging.getLogger("websockets").level == expected
    assert logging.getLogger("websockets.client").getEffectiveLevel() >= logging.INFO


def test_debug_logging_never_leaks_token(fake_ml, caplog, capsys):
    configure_logging("DEBUG")
    caplog.set_level(logging.DEBUG)

    async def scenario():
        async with fake_ml() as fake:
            async with running(fake.url, token=TOKEN, ping_interval_s=0.05,
                               baseline_provider=provider_of({"A-01": BASELINE})) as client:
                assert (await client.send_reading("A-01", 1.0, VITALS)).available
                assert (await client.set_baseline("A-01", BASELINE)).available
                await fake.wait_for(lambda: len(fake.messages("ping")) >= 2)
                fake.reject_status = 403  # next handshakes refused: the auth-failure path too
                await fake.drop()
                await eventually(lambda: events(caplog, "ml_auth_failed"))
            assert fake.handshakes[0].headers["x-ml-token"] == TOKEN  # the token was really sent

    run(scenario())

    assert events(caplog, "ml_connected")  # capture works
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
        assert TOKEN not in str(fields(record))
        assert TOKEN not in str(record.args)
    assert TOKEN not in caplog.text
    websockets_debug = [
        r for r in caplog.records
        if (r.name.startswith("websockets") or ".websockets" in r.name) and r.levelno < logging.INFO
    ]
    assert websockets_debug == []
    out = capsys.readouterr()
    assert "ml_connected" in out.out  # the JSON handler on stdout really ran
    assert TOKEN not in out.out
    assert TOKEN not in out.err


# ------------------------------------------------------------------ fix 2: cancelled caller
@pytest.mark.parametrize("concurrent", [1, 3])
def test_cancelled_send_reading_leaves_nothing_pending(fake_ml, caplog, concurrent):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            async with running(fake.url, timeout_s=5.0) as client:
                tasks = []
                for i in range(concurrent):
                    tasks.append(asyncio.create_task(client.send_reading(f"A-0{i}", 1.0, VITALS)))
                    await fake.wait_messages("reading", i + 1)
                assert len(client._pending) == concurrent  # in flight

                for task in tasks:
                    task.cancel()
                for task in tasks:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert_nothing_pending(client)

                # A late reply for a cancelled request is dropped, never delivered to a later caller.
                first = fake.messages("reading")[0]
                await fake.send({"type": "warming_up", "msg_id": first["msg_id"]})
                await eventually(lambda: any(fields(r).get("msg_id") == first["msg_id"]
                                             for r in events(caplog, "ml_reply_unmatched")))
                # A null-msg_id error has no stale FIFO entry to resolve either.
                await fake.send({"type": "error", "msg_id": None, "error": "late"})
                await eventually(lambda: any(fields(r).get("msg_id", "x") is None
                                             for r in events(caplog, "ml_reply_unmatched")))

                fake.scripts.pop("reading")
                out = await client.send_reading("B-01", 2.0, VITALS)
                assert out.reply["astronaut_id"] == "B-01"
                assert client.connected
                assert_nothing_pending(client)

    run(scenario())


def test_cancelled_caller_does_not_count_as_timeout(fake_ml, caplog):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            async with running(fake.url, timeout_s=5.0) as client:
                for _ in range(4):
                    task = asyncio.create_task(client.send_reading("A-01", 1.0, VITALS))
                    await fake.wait_messages("reading", len(fake.messages("reading")) + 1)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert client.connected
                assert len(fake.connections) == 1
            assert not events(caplog, "ml_timeout")

    run(scenario())


# ------------------------------------------------------------------ fix 3: stop() leaves nothing behind
def _other_tasks() -> list[asyncio.Task]:
    current = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not current and not t.done()]


def _client_tasks() -> list[asyncio.Task]:
    return [t for t in _other_tasks() if t.get_name().startswith("ml-client")]


def _install_loop_error_recorder() -> list[dict]:
    errors: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: errors.append(context))
    return errors


async def _assert_clean_loop(errors: list[dict]) -> None:
    await eventually(lambda: _other_tasks() == [], timeout=3.0)
    gc.collect()
    await asyncio.sleep(0)
    assert errors == [], [str(e.get("message")) for e in errors]


def test_stop_right_after_timeout_reconnect_leaves_no_tasks(fake_ml):
    async def scenario():
        errors = _install_loop_error_recorder()
        async with fake_ml() as fake:
            fake.hold("reading")
            client = new_client(fake.url, timeout_s=0.2)
            await client.start()
            await eventually(lambda: client.connected)
            for _ in range(3):
                await client.send_reading("A-01", 1.0, VITALS)
            # the 3rd timeout just scheduled the close of the socket: stop now
            await client.stop()
            assert client.connected is False
            assert_nothing_pending(client)
            assert _client_tasks() == []
        await _assert_clean_loop(errors)

    run(scenario())


def test_stop_after_drops_with_heartbeat_leaves_no_tasks(fake_ml):
    async def scenario():
        errors = _install_loop_error_recorder()
        async with fake_ml() as fake:
            client = new_client(fake.url, ping_interval_s=0.02)
            await client.start()
            try:
                for n in range(1, 4):
                    await eventually(lambda: client.connected)
                    await fake.wait_for(lambda: len(fake.last.messages) >= 2)  # heartbeat running
                    await fake.drop()
                    await fake.wait_connections(n + 1)
                await eventually(lambda: client.connected)
            finally:
                await client.stop()
            assert _client_tasks() == []
        await _assert_clean_loop(errors)

    run(scenario())


def test_stop_during_reconnect_backoff_leaves_no_tasks(fake_ml):
    async def scenario():
        errors = _install_loop_error_recorder()
        async with fake_ml() as fake:
            fake.reject_status = 403
            client = new_client(fake.url, reconnect_max_s=0.08)
            await client.start()
            await fake.wait_for(lambda: len(fake.handshakes) >= 3)
            await client.stop()
            assert _client_tasks() == []
            count = len(fake.handshakes)
            await asyncio.sleep(0.2)  # > 2x the capped backoff: proves the absence of a retry
            assert len(fake.handshakes) == count  # no retry after stop()
        await _assert_clean_loop(errors)

    run(scenario())


def test_stop_fails_in_flight_requests(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            fake.hold("reading")
            client = new_client(fake.url, timeout_s=5.0)
            await client.start()
            await eventually(lambda: client.connected)
            task = asyncio.create_task(client.send_reading("A-01", 1.0, VITALS))
            await fake.wait_messages("reading")
            await client.stop()
            out = await asyncio.wait_for(task, 1.0)
            assert out == MLOutcome(None, "connection_lost")
            assert client.connected is False
            assert_nothing_pending(client)
            assert (await client.send_reading("A-01", 2.0, VITALS)) == MLOutcome(None, "disconnected")
            await fake.wait_for(lambda: fake.connections[0].closed)

    run(scenario())


# ------------------------------------------------------------------ fix 4: baseline during handshake
@pytest.mark.parametrize("held", ["ping", "stored_baseline_ack"])
def test_set_baseline_during_handshake_is_delivered(fake_ml, held):
    async def scenario():
        async with fake_ml() as fake:
            release = asyncio.Event()
            store = {"A-01": BASELINE}

            async def gated(msg):
                if held == "ping" or msg.get("astronaut_id") == "A-01":
                    await release.wait()
                return fake.default_reply(msg)

            fake.scripts["ping" if held == "ping" else "set_baseline"] = gated
            client = new_client(fake.url, timeout_s=3.0, baseline_provider=provider_of(store))
            await client.start()
            try:
                await fake.wait_messages("ping" if held == "ping" else "set_baseline")
                assert client.connected is False  # handshake in progress, reply held

                new = {**BASELINE, "hr": 70.0}
                store["A-02"] = new  # persisted first, as PUT /baseline does
                out = await client.set_baseline("A-02", new)
                assert out.reply is None
                assert out.reason == "disconnected"  # D21: queued, not applied yet

                release.set()
                await eventually(lambda: client.connected)
                await fake.wait_for(lambda: bool(fake.messages("set_baseline", "A-02")))
                assert fake.messages("set_baseline", "A-02")[-1]["baseline"] == new
                assert len(fake.connections) == 1  # delivered on this connection, no reconnect needed
            finally:
                await client.stop()

    run(scenario())


def test_set_baseline_during_handshake_newest_wins(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            release = asyncio.Event()

            async def gated(msg):
                if msg.get("astronaut_id") == "A-01":
                    await release.wait()
                return fake.default_reply(msg)

            fake.scripts["set_baseline"] = gated
            store = {"A-01": BASELINE}
            client = new_client(fake.url, timeout_s=3.0, baseline_provider=provider_of(store))
            await client.start()
            try:
                await fake.wait_messages("set_baseline")
                older, newer = {**BASELINE, "hr": 70.0}, {**BASELINE, "hr": 75.0}
                for values in (older, newer):
                    store["A-02"] = values
                    await client.set_baseline("A-02", values)
                release.set()
                await eventually(lambda: client.connected)
                await fake.wait_for(lambda: bool(fake.messages("set_baseline", "A-02")))
                assert fake.messages("set_baseline", "A-02")[-1]["baseline"] == newer
            finally:
                await client.stop()

    run(scenario())


def test_set_baseline_while_disconnected_reaches_ml_on_next_connect(fake_ml):
    async def scenario():
        async with fake_ml() as fake:
            fake.reject_status = 403
            store: dict = {}
            provider = provider_of(store)
            async with running(fake.url, wait_connected=False, baseline_provider=provider) as client:
                await fake.wait_for(lambda: len(fake.handshakes) >= 1)
                store["A-05"] = BASELINE
                assert (await client.set_baseline("A-05", BASELINE)) == MLOutcome(None, "disconnected")
                fake.reject_status = None
                await eventually(lambda: client.connected)
                assert fake.messages("set_baseline", "A-05")[-1]["baseline"] == BASELINE

    run(scenario())


# ------------------------------------------------------------------ lifespan wiring (app/main.py)
def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not met within {timeout} s")
        time.sleep(0.01)


def test_lifespan_connects_to_ml_and_resends_stored_baselines(db_path, open_repo, threaded_fake_ml):
    async def seed():
        async with open_repo(db_path) as (_db, repo):
            await repo.set_baseline("A-01", BASELINE)

    asyncio.run(seed())
    fake = threaded_fake_ml.fake
    settings = Settings(db_path=db_path, ml_url=threaded_fake_ml.url, ml_token=TOKEN, ml_timeout_s=1.0,
                        ml_ping_interval_s=60.0, ml_reconnect_max_s=0.1)
    app = create_app(settings)
    with TestClient(app) as client:
        assert isinstance(app.state.ml, WsMLClient)
        assert isinstance(app.state.contextual, NoopContextual)
        threaded_fake_ml.wait_for(lambda: bool(fake.messages("set_baseline", "A-01")))
        _wait_until(lambda: client.get("/ready").json().get("mode") == "ml")
        body = client.get("/ready").json()
        assert body["checks"] == {"db": "ok", "ml": "ok"}
        assert body["model_version"] == "gru_v1"
        assert fake.handshakes[0].headers["x-ml-token"] == TOKEN
        assert fake.messages("set_baseline", "A-01")[0]["baseline"] == BASELINE
    threaded_fake_ml.wait_for(lambda: all(c.closed for c in fake.connections))
    assert isinstance(app.state.ml, MLPlaceholder)
    assert app.state.ml.connected is False
