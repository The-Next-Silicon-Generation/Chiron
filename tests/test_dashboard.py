"""WS /ws/dashboard and the Broadcaster (T001 I3, item 7). Contract: docs/api/websockets.md §2.

- On connect: one snapshot frame (array, latest message per astronaut, ordered by astronaut_id,
  `[]` when empty); stored records that break the contract are skipped (R3).
- Then one object per triaged reading, in processing order; same shape as GET .../latest.
- No live message is lost while the snapshot is loading (snapshot taken under the broadcast lock).
- Full client queue (slow consumer) -> close 1013 and unregistered; a send slower than
  SEND_TIMEOUT_S -> close 1013 (note 5).
- Disconnect -> client_count 0, no pump/drain task left. Inbound frames are ignored.
- Shutdown closes every dashboard (close_all) and resets app.state (note 6: repo None).
"""

import asyncio
import json
import logging

import pytest

from app.main import MLPlaceholder, create_app
from app.routers import dashboard as dashboard_router
from app.services.broadcaster import CLOSE, Broadcaster, DashboardClient
from ws_support import (
    NORMAL,
    T0,
    expect_close,
    expect_silence,
    live_task_names,
    openapi_validate,
    query,
    reading,
    recv_json,
    wait_until,
)


def ingest(client, *messages):
    """Send readings over one ingest connection; return the acks."""
    acks = []
    with client.websocket_connect("/ws/vitals") as ws:
        for message in messages:
            ws.send_json(message)
            acks.append(recv_json(ws))
    for ack in acks:
        assert ack["type"] == "ack", ack
    return acks


def drain_queue(client: DashboardClient) -> list:
    frames = []
    while not client.queue.empty():
        frames.append(client.queue.get_nowait())
    return frames


# ------------------------------------------------------------------ snapshot
def test_snapshot_is_empty_array_when_no_readings(client):
    with client.websocket_connect("/ws/dashboard") as dash:
        assert recv_json(dash) == []
        expect_silence(dash)


def test_snapshot_is_empty_when_astronaut_has_only_a_baseline(client):
    r = client.put("/api/v1/crew/B-1/baseline", json=NORMAL)
    assert r.status_code == 200
    with client.websocket_connect("/ws/dashboard") as dash:
        assert recv_json(dash) == []


def test_snapshot_latest_per_astronaut_ordered_by_id(client):
    ingest(
        client,
        reading("C-3", timestamp=T0, name="Ceres"),
        reading("A-1", timestamp=T0 + 10, name="Ares"),
        reading("A-1", timestamp=T0 + 20, vitals={**NORMAL, "spo2": 91}),
        reading("A-1", timestamp=T0 + 15),  # older device timestamp arrives last: not the latest
        reading("B-2", timestamp=T0 + 5),
    )
    with client.websocket_connect("/ws/dashboard") as dash:
        snapshot = recv_json(dash)
    assert isinstance(snapshot, list)
    assert [m["astronaut_id"] for m in snapshot] == ["A-1", "B-2", "C-3"]
    a1 = snapshot[0]
    assert a1["ts"] == round((T0 + 20) * 1000)
    assert a1["name"] == "Ares"
    assert a1["vitals"]["spo2"] == 91
    assert a1["ml"]["level"] == 1
    assert snapshot[1]["name"] == "B-2"  # no name ever given -> id
    for message in snapshot:
        openapi_validate(message, "DashboardMessage")
        assert message == client.get(f"/api/v1/crew/{message['astronaut_id']}/latest").json()


def test_snapshot_skips_records_that_break_the_contract(client, db_path, caplog):
    ingest(client, reading("A-1"), reading("B-2"))
    # Corrupt the stored ml block of B-2 (CHECKed columns stay valid, ml_json breaks the contract).
    import sqlite3

    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute("UPDATE triage_events SET ml_json = '{}' WHERE astronaut_id = 'B-2'")
        conn.commit()
    finally:
        conn.close()
    caplog.set_level(logging.WARNING)
    with client.websocket_connect("/ws/dashboard") as dash:
        snapshot = recv_json(dash)
    assert [m["astronaut_id"] for m in snapshot] == ["A-1"]
    assert [r for r in caplog.records if r.getMessage() == "dashboard_snapshot_record_invalid"]


# ------------------------------------------------------------------ live messages
def test_live_message_matches_rest_latest_and_contract(client):
    with client.websocket_connect("/ws/dashboard") as dash:
        assert recv_json(dash) == []
        [ack] = ingest(client, reading("A-1", name="Ares", vitals={**NORMAL, "temp": None}))
        live = recv_json(dash)
    assert isinstance(live, dict)
    openapi_validate(live, "DashboardMessage")
    assert live["astronaut_id"] == "A-1"
    assert live["name"] == "Ares"
    assert live["ts"] == ack["ts"] == 1731672000000
    assert set(live["vitals"]) == {"hr", "spo2", "sbp", "resp"}  # null vital omitted
    assert live["ml"]["level"] == ack["level"]
    assert live == client.get("/api/v1/crew/A-1/latest").json()


def test_live_messages_in_processing_order(client):
    with client.websocket_connect("/ws/dashboard") as dash:
        recv_json(dash)
        ingest(client, *[reading("A-1", timestamp=T0 + i) for i in range(5)], reading("B-2", timestamp=T0))
        received = [recv_json(dash) for _ in range(6)]
        expect_silence(dash)
    assert [(m["astronaut_id"], m["ts"]) for m in received] == [
        *[("A-1", round((T0 + i) * 1000)) for i in range(5)],
        ("B-2", round(T0 * 1000)),
    ]


def test_every_dashboard_gets_every_message(client):
    with client.websocket_connect("/ws/dashboard") as d1, client.websocket_connect("/ws/dashboard") as d2:
        recv_json(d1)
        recv_json(d2)
        wait_until(lambda: client.app.state.broadcaster.client_count == 2)
        ingest(client, reading("A-1"))
        assert recv_json(d1) == recv_json(d2)


def test_new_dashboard_gets_snapshot_then_live(client):
    ingest(client, reading("A-1", timestamp=T0))
    with client.websocket_connect("/ws/dashboard") as dash:
        snapshot = recv_json(dash)
        assert [m["ts"] for m in snapshot] == [round(T0 * 1000)]
        ingest(client, reading("A-1", timestamp=T0 + 1))
        live = recv_json(dash)
    assert live["ts"] == round((T0 + 1) * 1000)


def test_inbound_frames_are_ignored(client):
    with client.websocket_connect("/ws/dashboard") as dash:
        assert recv_json(dash) == []
        dash.send_text("hello")
        dash.send_text(json.dumps(reading("A-1")))  # an ingest message here is not ingested
        dash.send_bytes(b"\x00\x01")
        expect_silence(dash)
        assert client.app.state.broadcaster.client_count == 1
        assert client.get("/api/v1/crew").json() == []
        ingest(client, reading("A-1"))
        assert recv_json(dash)["astronaut_id"] == "A-1"  # still connected and served


# ------------------------------------------------------------------ disconnect / close
def test_disconnect_unregisters_and_leaves_no_tasks(client):
    broadcaster = client.app.state.broadcaster
    with client.websocket_connect("/ws/dashboard") as dash:
        recv_json(dash)
        wait_until(lambda: broadcaster.client_count == 1)
        assert {"dashboard-pump", "dashboard-drain"} <= set(live_task_names(client))
        dash.close(1000)
        wait_until(lambda: broadcaster.client_count == 0)
        wait_until(lambda: not {"dashboard-pump", "dashboard-drain"} & set(live_task_names(client)))
    # broadcasting to nobody still works
    ingest(client, reading("A-1"))
    assert broadcaster.client_count == 0


def test_full_queue_closes_with_1013_and_unregisters(client):
    small = Broadcaster(queue_size=1)
    client.app.state.broadcaster = small  # the dashboard router reads state.broadcaster

    async def burst() -> list[int]:
        # No await point between the broadcasts: the pump cannot drain in between.
        return [await small.broadcast({"n": i}) for i in range(3)]

    with client.websocket_connect("/ws/dashboard") as dash:
        assert recv_json(dash) == []
        wait_until(lambda: small.client_count == 1)
        delivered = client.portal.call(burst)
        assert delivered == [1, 0, 0]
        assert small.client_count == 0  # dropped immediately
        expect_close(dash, 1013)  # pending frames discarded, then closed
    wait_until(lambda: not {"dashboard-pump", "dashboard-drain"} & set(live_task_names(client)))


def test_close_all_closes_open_dashboards_with_1013(client):
    broadcaster = client.app.state.broadcaster
    with client.websocket_connect("/ws/dashboard") as d1, client.websocket_connect("/ws/dashboard") as d2:
        recv_json(d1)
        recv_json(d2)
        wait_until(lambda: broadcaster.client_count == 2)
        client.portal.call(broadcaster.close_all)
        expect_close(d1, 1013)
        expect_close(d2, 1013)
        assert broadcaster.client_count == 0


def test_shutdown_closes_dashboards_and_resets_state(settings):
    app = create_app(settings)

    async def scenario():
        async with app.router.lifespan_context(app):
            assert app.state.repo is not None
            client = await app.state.broadcaster.register(lambda: _empty())
            assert app.state.broadcaster.client_count == 1
        return client

    client = asyncio.run(scenario())
    assert app.state.broadcaster.client_count == 0
    assert client.dropped
    assert drain_queue(client) == [CLOSE]
    assert app.state.repo is None  # note 6
    assert app.state.db is None
    assert isinstance(app.state.ml, MLPlaceholder)


async def _empty() -> list:
    return []


def test_dashboard_without_lifespan_gets_empty_snapshot(settings):
    from fastapi.testclient import TestClient

    c = TestClient(create_app(settings))
    with c.websocket_connect("/ws/dashboard") as dash:
        assert recv_json(dash) == []


# ------------------------------------------------------------------ send timeout (note 5)
class _HangingSocket:
    def __init__(self, hang_close: bool = False) -> None:
        self.closed_with: int | None = None
        self.sent: list[str] = []
        self.hang_close = hang_close

    async def send_text(self, frame: str) -> None:
        await asyncio.Event().wait()  # never completes

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code
        if self.hang_close:
            await asyncio.Event().wait()


@pytest.mark.parametrize("hang_close", [False, True], ids=["close-ok", "close-hangs"])
def test_slow_send_times_out_and_closes_1013(monkeypatch, caplog, hang_close):
    monkeypatch.setattr(dashboard_router, "SEND_TIMEOUT_S", 0.05)
    caplog.set_level(logging.WARNING)
    socket = _HangingSocket(hang_close)
    client = DashboardClient()
    client.offer("[]")

    async def scenario():
        await asyncio.wait_for(dashboard_router._pump(socket, client), 2.0)

    asyncio.run(scenario())
    assert socket.closed_with == 1013
    assert [r for r in caplog.records if r.getMessage() == "dashboard_send_timeout"]


def test_pump_closes_1013_on_close_sentinel():
    socket = _HangingSocket()
    client = DashboardClient()
    client.drop()
    asyncio.run(asyncio.wait_for(dashboard_router._pump(socket, client), 2.0))
    assert socket.closed_with == 1013


def test_send_timeout_constant_is_bounded():
    assert 0 < dashboard_router.SEND_TIMEOUT_S <= 30


# ------------------------------------------------------------------ Broadcaster unit
def test_broadcaster_no_message_lost_while_snapshot_loads():
    async def scenario():
        b = Broadcaster()
        loading, gate = asyncio.Event(), asyncio.Event()

        async def loader():
            loading.set()
            await gate.wait()
            return [{"snapshot": True}]

        registering = asyncio.create_task(b.register(loader))
        await loading.wait()
        live = asyncio.create_task(b.broadcast({"live": 1}))
        await asyncio.sleep(0.01)
        assert not live.done()  # waits for the snapshot (same lock)
        gate.set()
        client = await registering
        assert await live == 1
        return [json.loads(f) for f in drain_queue(client)]

    assert asyncio.run(scenario()) == [[{"snapshot": True}], {"live": 1}]


def test_broadcaster_snapshot_failure_gives_empty_array_and_keeps_client(caplog):
    caplog.set_level(logging.ERROR)

    async def scenario():
        b = Broadcaster()

        async def broken():
            raise RuntimeError("db down")

        client = await b.register(broken)
        await b.broadcast({"live": 1})
        return b, client

    b, client = asyncio.run(scenario())
    assert b.client_count == 1
    assert [json.loads(f) for f in drain_queue(client)] == [[], {"live": 1}]
    assert [r for r in caplog.records if r.getMessage() == "dashboard_snapshot_failed"]


def test_broadcaster_full_queue_drops_client():
    async def scenario():
        b = Broadcaster(queue_size=2)
        client = await b.register(_empty)  # snapshot = frame 1
        first = await b.broadcast({"n": 1})  # frame 2: queue full now
        second = await b.broadcast({"n": 2})  # full -> dropped
        third = await b.broadcast({"n": 3})  # not a client any more
        return b, client, (first, second, third)

    b, client, delivered = asyncio.run(scenario())
    assert delivered == (1, 0, 0)
    assert b.client_count == 0
    assert client.dropped
    assert drain_queue(client) == [CLOSE]  # pending frames discarded, only the close sentinel


def test_broadcaster_unregister_is_idempotent():
    async def scenario():
        b = Broadcaster()
        client = await b.register(_empty)
        b.unregister(client)
        b.unregister(client)
        return b, await b.broadcast({"n": 1})

    b, delivered = asyncio.run(scenario())
    assert b.client_count == 0
    assert delivered == 0


def test_broadcaster_frames_are_utf8_json():
    async def scenario():
        b = Broadcaster()
        client = await b.register(_empty)
        await b.broadcast({"name": "Atención inmediata"})
        return drain_queue(client)

    frames = asyncio.run(scenario())
    assert "Atención inmediata" in frames[1]  # ensure_ascii=False
    assert json.loads(frames[1]) == {"name": "Atención inmediata"}


def test_stored_dashboard_rows_match_live(client, db_path):
    with client.websocket_connect("/ws/dashboard") as dash:
        recv_json(dash)
        ingest(client, reading("A-1"))
        live = recv_json(dash)
    [row] = query(db_path, "SELECT ml_json FROM triage_events")
    assert json.loads(row["ml_json"]) == live["ml"]
