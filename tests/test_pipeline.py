"""app/services/pipeline.py unit tests (T001 I3, item 7; D19, D20, D25).

Each test runs one asyncio.run(...) with a real SQLite repository under tmp_path, the real
Broadcaster and a StubML (tests/ws_support.py) in a plain state object.

- D19 carry-forward: a missing vital is scored with the last value of at most 10 s (10.0 s
  carried, 10.1 s not); carried vitals appear in ml.news2.per_vital and context carried, never
  in dashboard vitals / flags; newest timestamp wins; per astronaut.
- D25: reading + triage event in one transaction; on failure nothing is stored, last_seen,
  carry-forward and name caches are unchanged, nothing is broadcast; no repo -> ML not called.
- Per-astronaut ordering (ML calls and DB order); other astronauts not blocked.
- ts_source device / server; names; ML / contextual / broadcast failures do not lose the ack.
"""

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from app.adapters.ml_client import MLOutcome
from app.repository.db import DatabaseError
from app.schemas import IngestMessage
from app.services.broadcaster import Broadcaster
from app.services.pipeline import Pipeline, PipelineUnavailable
from ws_support import (
    NORMAL,
    T0,
    StubML,
    count,
    install_triage_failure,
    prediction,
    query,
    reading,
    remove_triage_failure,
)

CLOCK = 1800000000.0  # server "now" for ts_source=server


def msg(*args, **kwargs) -> IngestMessage:
    return IngestMessage.model_validate(reading(*args, **kwargs))


async def _empty() -> list:
    return []


class Harness:
    """Pipeline + live dashboard client + stub ML on one repository."""

    def __init__(self, repo, ml=None, contextual=None, broadcaster=None):
        self.state = SimpleNamespace(repo=repo, ml=ml or StubML(connected=False, model_version=None),
                                     contextual=contextual)
        self.broadcaster = broadcaster or Broadcaster()
        self.pipeline = Pipeline(self.state, self.broadcaster, clock=lambda: CLOCK)
        self.dashboard = None

    async def connect_dashboard(self):
        self.dashboard = await self.broadcaster.register(_empty)
        assert self.dashboard.queue.get_nowait() == "[]"

    def live(self) -> list[dict]:
        frames = []
        while not self.dashboard.queue.empty():
            frames.append(json.loads(self.dashboard.queue.get_nowait()))
        return frames


def run(open_repo, db_path, scenario, **harness_kwargs):
    async def main():
        async with open_repo(db_path) as (_db, repo):
            h = Harness(repo, **harness_kwargs)
            await h.connect_dashboard()
            return await scenario(h)

    return asyncio.run(main())


def context_of(db_path, ts):
    [row] = query(db_path, "SELECT context_json FROM triage_events WHERE ts = ?", (ts,))
    return json.loads(row["context_json"])


# ------------------------------------------------------------------ basics
def test_process_returns_ack_and_broadcasts(open_repo, db_path):
    async def scenario(h):
        ack = await h.pipeline.process(msg(msg_id="p-1", name="Ares"))
        return ack, h.live()

    ack, live = run(open_repo, db_path, scenario)
    assert ack == {
        "type": "ack", "msg_id": "p-1", "astronaut_id": "A-01", "ts": 1731672000000,
        "level": 0, "level_name": "Rangos normales", "source": "news2",
    }
    [message] = live
    assert message["name"] == "Ares"
    assert message["ml"]["level"] == ack["level"]
    [event] = query(db_path, "SELECT ml_json FROM triage_events")
    assert json.loads(event["ml_json"]) == message["ml"]


def test_ts_source_device_and_server(open_repo, db_path):
    async def scenario(h):
        device = await h.pipeline.process(msg(msg_id="d", timestamp=T0))
        server = await h.pipeline.process(msg(msg_id="s", timestamp=None))
        explicit = await h.pipeline.process(msg(msg_id="e", timestamp=None), received_at=CLOCK + 5)
        return device, server, explicit

    device, server, explicit = run(open_repo, db_path, scenario)
    assert device["ts"] == round(T0 * 1000)
    assert server["ts"] == round(CLOCK * 1000)  # injected clock
    assert explicit["ts"] == round((CLOCK + 5) * 1000)  # received_at wins over the clock
    rows = {r["msg_id"]: r for r in query(db_path, "SELECT * FROM readings")}
    assert (rows["d"]["ts_source"], rows["d"]["ts"]) == ("device", T0)
    assert (rows["s"]["ts_source"], rows["s"]["ts"], rows["s"]["received_at"]) == ("server", CLOCK, CLOCK)
    assert (rows["e"]["ts_source"], rows["e"]["ts"]) == ("server", CLOCK + 5)


def test_context_v1_has_empty_carried_when_nothing_carried(open_repo, db_path):
    async def scenario(h):
        await h.pipeline.process(msg())

    run(open_repo, db_path, scenario)
    context = context_of(db_path, T0)
    assert context["version"] == 1
    assert context["astronaut_id"] == "A-01"
    assert context["timestamp"] == T0
    assert context["ml"] is None
    assert context["triage"]["news2"]["carried"] == {}
    assert context["triage"]["news2"]["missing"] == []


# ------------------------------------------------------------------ D19 carry-forward
@pytest.mark.parametrize(
    ("age", "carried"), [(0.0, True), (5.0, True), (10.0, True), (10.1, False), (60.0, False)]
)
def test_carry_forward_window(open_repo, db_path, age, carried):
    async def scenario(h):
        await h.pipeline.process(msg(timestamp=T0, vitals={**NORMAL, "spo2": 88}))  # spo2 88 scores 3
        h.live()
        ack = await h.pipeline.process(msg(timestamp=T0 + age, vitals={**NORMAL, "spo2": None}))
        return ack, h.live()

    ack, [live] = run(open_repo, db_path, scenario)
    per_vital = live["ml"]["news2"]["per_vital"]
    news2_ctx = context_of(db_path, T0 + age) if age else None
    assert "spo2" not in live["vitals"]  # raw reading only
    assert "spo2" not in live["ml"]["flags"]
    if carried:
        assert per_vital["spo2"] == 3
        assert live["ml"]["news2"]["total"] == 3
        assert ack["level"] == 1  # single parameter 3 -> level 1
        if news2_ctx is not None:
            assert news2_ctx["triage"]["news2"]["carried"] == {"spo2": {"value": 88, "timestamp": T0}}
            assert "spo2" not in news2_ctx["triage"]["news2"]["missing"]
            assert "spo2" not in news2_ctx["vitals"]
    else:
        assert "spo2" not in per_vital
        assert live["ml"]["news2"]["total"] == 0
        assert ack["level"] == 0
        ctx = context_of(db_path, T0 + age)
        assert ctx["triage"]["news2"]["carried"] == {}
        assert "spo2" in ctx["triage"]["news2"]["missing"]


def test_carry_forward_newest_timestamp_wins(open_repo, db_path):
    async def scenario(h):
        await h.pipeline.process(msg(timestamp=T0, vitals={**NORMAL, "spo2": 88}))
        await h.pipeline.process(msg(timestamp=T0 - 3, vitals={**NORMAL, "spo2": 99}))  # older, arrives later
        await h.pipeline.process(msg(timestamp=T0 + 4, vitals={**NORMAL, "spo2": None}))

    run(open_repo, db_path, scenario)
    carried = context_of(db_path, T0 + 4)["triage"]["news2"]["carried"]
    assert carried == {"spo2": {"value": 88, "timestamp": T0}}


def test_carry_forward_not_backwards_in_time(open_repo, db_path):
    # A reading older than the last known value does not use a value from its future.
    async def scenario(h):
        await h.pipeline.process(msg(timestamp=T0, vitals={**NORMAL, "spo2": 88}))
        await h.pipeline.process(msg(timestamp=T0 - 2, vitals={**NORMAL, "spo2": None}))

    run(open_repo, db_path, scenario)
    assert context_of(db_path, T0 - 2)["triage"]["news2"]["carried"] == {}


def test_carry_forward_is_per_astronaut(open_repo, db_path):
    async def scenario(h):
        await h.pipeline.process(msg("A-01", timestamp=T0, vitals={**NORMAL, "spo2": 88}))
        await h.pipeline.process(msg("B-02", timestamp=T0 + 1, vitals={**NORMAL, "spo2": None}))
        return h.live()

    live = run(open_repo, db_path, scenario)
    assert "spo2" not in live[1]["ml"]["news2"]["per_vital"]


def test_carry_forward_several_vitals(open_repo, db_path):
    async def scenario(h):
        await h.pipeline.process(msg(timestamp=T0, vitals={"hr": 135, "sbp": 85, "resp": 14}))
        await h.pipeline.process(msg(timestamp=T0 + 2, vitals={"resp": 14}))
        return h.live()

    live = run(open_repo, db_path, scenario)[-1]
    assert live["vitals"] == {"resp": 14}
    assert set(live["ml"]["flags"]) == {"resp"}
    assert live["ml"]["news2"]["per_vital"] == {"hr": 3, "sbp": 3, "resp": 0}
    assert live["ml"]["level"] == 1  # total 6 -> level 1
    assert live["ml"]["shock_index"] is None  # raw reading has no hr / sbp


# ------------------------------------------------------------------ D25 atomicity
def test_failure_stores_nothing_and_keeps_caches(open_repo, db_path):
    stub = StubML(lambda a, t, v: MLOutcome({"type": "warming_up", "msg_id": "m", "astronaut_id": a}))

    async def scenario(h):
        await h.pipeline.process(msg(msg_id="ok", name="Ares", timestamp=T0, vitals={**NORMAL, "spo2": 98}))
        h.live()
        install_triage_failure(db_path)
        try:
            with pytest.raises(DatabaseError):  # the database error propagates to the ingest router
                await h.pipeline.process(
                    msg(msg_id="bad", name="Renamed", timestamp=T0 + 2, vitals={**NORMAL, "spo2": 85})
                )
        finally:
            remove_triage_failure(db_path)
        lost = h.live()
        ack = await h.pipeline.process(msg(msg_id="next", timestamp=T0 + 3, vitals={**NORMAL, "spo2": None}))
        return lost, ack, h.live()

    lost, ack, [live] = run(open_repo, db_path, scenario, ml=stub)
    assert lost == []  # the failed reading was not broadcast
    assert query(db_path, "SELECT msg_id FROM readings ORDER BY id") == [{"msg_id": "ok"}, {"msg_id": "next"}]
    assert count(db_path, "triage_events") == 2
    # ML was already called for the failed reading (documented side effect, D25)
    assert [r[1] for r in stub.readings] == [T0, T0 + 2, T0 + 3]
    # name cache and carry-forward state come from the last *committed* reading
    assert live["name"] == "Ares"
    carried = context_of(db_path, T0 + 3)["triage"]["news2"]["carried"]
    assert carried == {"spo2": {"value": 98, "timestamp": T0}}
    assert live["ml"]["news2"]["per_vital"]["spo2"] == 0
    assert ack["msg_id"] == "next"
    [astronaut] = query(db_path, "SELECT name, last_seen FROM astronauts")
    assert astronaut == {"name": "Ares", "last_seen": T0 + 3}


def test_failure_leaves_last_seen_unchanged(open_repo, db_path):
    async def scenario(h):
        await h.pipeline.process(msg(timestamp=T0))
        install_triage_failure(db_path)
        try:
            with pytest.raises(DatabaseError):
                await h.pipeline.process(msg(timestamp=T0 + 50, name="Other"))
        finally:
            remove_triage_failure(db_path)

    run(open_repo, db_path, scenario)
    assert query(db_path, "SELECT name, last_seen FROM astronauts") == [{"name": "A-01", "last_seen": T0}]
    assert count(db_path, "readings") == 1


def test_failure_does_not_hold_the_astronaut_lock(open_repo, db_path):
    async def scenario(h):
        install_triage_failure(db_path)
        try:
            with pytest.raises(DatabaseError):
                await h.pipeline.process(msg(timestamp=T0))
        finally:
            remove_triage_failure(db_path)
        return await asyncio.wait_for(h.pipeline.process(msg(timestamp=T0 + 1)), 2.0)

    ack = run(open_repo, db_path, scenario)
    assert ack["type"] == "ack"


def test_no_repo_raises_and_ml_not_called(open_repo, db_path):
    stub = StubML()

    async def scenario(h):
        h.state.repo = None
        with pytest.raises(PipelineUnavailable):
            await h.pipeline.process(msg())
        return h.live()

    assert run(open_repo, db_path, scenario, ml=stub) == []
    assert stub.readings == []
    assert count(db_path, "readings") == 0


# ------------------------------------------------------------------ ordering
def test_same_astronaut_is_serialised_other_astronauts_are_not(open_repo, db_path):
    stub = StubML(lambda a, t, v: MLOutcome({"type": "warming_up", "msg_id": "m", "astronaut_id": a}))
    stub.hold_ts = {T0}

    async def scenario(h):
        first = asyncio.create_task(h.pipeline.process(msg("A-01", msg_id="a1", timestamp=T0)))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(h.pipeline.process(msg("A-01", msg_id="a2", timestamp=T0 + 1)))
        other = asyncio.create_task(h.pipeline.process(msg("B-02", msg_id="b1", timestamp=T0 + 1)))
        await asyncio.wait_for(other, 2.0)  # not blocked by A-01
        await asyncio.sleep(0.02)
        assert not first.done() and not second.done()
        assert [r[1] for r in stub.readings if r[0] == "A-01"] == [T0]  # second waits before ML
        await stub.release()
        await asyncio.wait_for(asyncio.gather(first, second), 2.0)
        return [m["astronaut_id"] + "@" + str(m["ts"]) for m in h.live()]

    order = run(open_repo, db_path, scenario, ml=stub)
    assert [r[1] for r in stub.readings if r[0] == "A-01"] == [T0, T0 + 1]
    assert query(db_path, "SELECT msg_id FROM readings WHERE astronaut_id = 'A-01' ORDER BY id") == [
        {"msg_id": "a1"},
        {"msg_id": "a2"},
    ]
    a_order = [o for o in order if o.startswith("A-01")]
    assert a_order == [f"A-01@{round(T0 * 1000)}", f"A-01@{round((T0 + 1) * 1000)}"]


# ------------------------------------------------------------------ names
def test_display_name_resolution_and_restart(open_repo, db_path):
    async def scenario(h):
        await h.pipeline.process(msg(timestamp=T0))
        await h.pipeline.process(msg(timestamp=T0 + 1, name="Ares"))
        await h.pipeline.process(msg(timestamp=T0 + 2))
        names = [m["name"] for m in h.live()]
        restarted = Pipeline(h.state, h.broadcaster, clock=lambda: CLOCK)  # empty caches
        await restarted.process(msg(timestamp=T0 + 3))
        return names + [h.live()[0]["name"]]

    assert run(open_repo, db_path, scenario) == ["A-01", "Ares", "Ares", "Ares"]


# ------------------------------------------------------------------ ML / contextual / broadcast
def test_prediction_gate_passed_reaches_ack(open_repo, db_path):
    stub = StubML(lambda a, t, v: MLOutcome(prediction(level=2)), model_version="pong")

    async def scenario(h):
        return await h.pipeline.process(msg()), h.live()

    ack, [live] = run(open_repo, db_path, scenario, ml=stub)
    assert (ack["level"], ack["source"]) == (2, "ml")
    ml = live["ml"]
    assert (ml["status"], ml["model_version"], ml["prob"]) == ("prediction", "gru_v1", 0.83)
    assert context_of(db_path, T0)["ml"]["type"] == "prediction"


def test_ml_exception_falls_back_to_news2(open_repo, db_path, caplog):
    stub = StubML(connected=True)
    stub.raise_on_reading = True
    caplog.set_level(logging.ERROR)

    async def scenario(h):
        return await h.pipeline.process(msg()), h.live()

    ack, [live] = run(open_repo, db_path, scenario, ml=stub)
    assert ack["source"] == "news2"
    assert live["ml"]["status"] == "unavailable"
    assert [r for r in caplog.records if r.getMessage() == "ml_send_failed"]


def test_contextual_receives_full_context_and_failure_is_ignored(open_repo, db_path, caplog):
    seen = []

    class Contextual:
        async def evaluate(self, context):
            seen.append(context)
            raise RuntimeError("contextual down")

    caplog.set_level(logging.ERROR)

    async def scenario(h):
        return await h.pipeline.process(msg())

    ack = run(open_repo, db_path, scenario, contextual=Contextual())
    assert ack["type"] == "ack"
    [context] = seen
    assert context == context_of(db_path, T0)
    assert [r for r in caplog.records if r.getMessage() == "contextual_failed"]


def test_broadcast_failure_still_acks_and_stores(open_repo, db_path, caplog):
    class BrokenBroadcaster(Broadcaster):
        async def broadcast(self, message):
            raise RuntimeError("fan-out failed")

    caplog.set_level(logging.ERROR)

    async def scenario(h):
        return await h.pipeline.process(msg())

    ack = run(open_repo, db_path, scenario, broadcaster=BrokenBroadcaster())
    assert ack["type"] == "ack"
    assert count(db_path, "triage_events") == 1
    assert [r for r in caplog.records if r.getMessage() == "dashboard_broadcast_failed"]


def test_ml_receives_raw_reading(open_repo, db_path):
    stub = StubML()

    async def scenario(h):
        await h.pipeline.process(msg(timestamp=T0, vitals={**NORMAL, "spo2": 88}))
        await h.pipeline.process(msg(timestamp=T0 + 1, vitals={**NORMAL, "spo2": None}))

    run(open_repo, db_path, scenario, ml=stub)
    # the carried value is for NEWS2 only: the ML service gets the raw reading (it forward-fills itself)
    assert stub.readings[1] == ("A-01", T0 + 1, {**NORMAL, "spo2": None})
