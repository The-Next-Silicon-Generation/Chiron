"""app/repository/repo.py (T001 I1, repository item 4).

Times in the repository are epoch seconds (float); ms conversion is the API layer's job.
"""

import asyncio

import pytest

from app.repository.db import DatabaseError
from app.repository.repo import Astronaut, Baseline, TriageRecord
from app.schemas import DashboardMl

BASELINE = {"hr": 65.0, "spo2": 98.0, "sbp": 112.0, "resp": 14.0, "temp": 36.8}
FULL = {"hr": 72.0, "spo2": 98.0, "sbp": 118.0, "resp": 14.0, "temp": 36.7}


def run(coro):
    return asyncio.run(coro)


async def add(repo, make_ml, astronaut_id, ts, vitals=None, level=0, name=None, ts_source="device"):
    """Insert one reading + its triage event; return the reading id."""
    rid = await repo.insert_reading(astronaut_id, ts, ts_source, vitals or FULL, name=name)
    await repo.insert_triage_event(rid, astronaut_id, ts, make_ml(level))
    return rid


# ------------------------------------------------------------------ astronauts
def test_upsert_creates_with_id_as_default_name(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            a = await repo.upsert_astronaut("A-01")
            assert isinstance(a, Astronaut)
            assert (a.id, a.name, a.last_seen) == ("A-01", "A-01", None)
            assert a.created_at > 0

    run(scenario())


def test_upsert_renames_and_keeps_name_when_none(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            first = await repo.upsert_astronaut("A-01", "Ares")
            assert first.name == "Ares"
            renamed = await repo.upsert_astronaut("A-01", "Artemis")
            assert renamed.name == "Artemis"
            assert renamed.created_at == first.created_at
            kept = await repo.upsert_astronaut("A-01")
            assert kept.name == "Artemis"
            kept2 = await repo.upsert_astronaut("A-01", "")
            assert kept2.name == "Artemis"
            assert len(await repo.list_astronauts()) == 1

    run(scenario())


def test_get_astronaut_unknown_is_none(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            assert await repo.get_astronaut("nobody") is None

    run(scenario())


def test_list_astronauts_ordered_by_id(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            for aid in ("C-3", "A-1", "B-2"):
                await repo.upsert_astronaut(aid)
            return [a.id for a in await repo.list_astronauts()]

    assert run(scenario()) == ["A-1", "B-2", "C-3"]


@pytest.mark.parametrize("bad_id", ["bad id", "a" * 65, "ñ"])
def test_upsert_bad_id_rejected_by_db(open_repo, db_path, bad_id):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            with pytest.raises(DatabaseError):
                await repo.upsert_astronaut(bad_id)
            assert await repo.list_astronauts() == []

    run(scenario())


def test_upsert_too_long_name_rejected(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            with pytest.raises(DatabaseError):
                await repo.upsert_astronaut("A-01", "n" * 65)
            assert await repo.get_astronaut("A-01") is None  # whole transaction rolled back

    run(scenario())


# ------------------------------------------------------------------ baselines
def test_set_baseline_creates_astronaut(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            b = await repo.set_baseline("B-01", BASELINE)
            assert isinstance(b, Baseline)
            assert b.astronaut_id == "B-01"
            assert b.values == BASELINE
            a = await repo.get_astronaut("B-01")
            assert a is not None and a.name == "B-01" and a.last_seen is None
            stored = await repo.get_baseline("B-01")
            assert stored.values == BASELINE
            assert stored.updated_at == pytest.approx(b.updated_at)

    run(scenario())


def test_set_baseline_keeps_existing_name(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await repo.upsert_astronaut("B-01", "Ares")
            await repo.set_baseline("B-01", BASELINE)
            assert (await repo.get_astronaut("B-01")).name == "Ares"

    run(scenario())


def test_set_baseline_upserts(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await repo.set_baseline("B-01", BASELINE)
            await repo.set_baseline("B-01", {**BASELINE, "hr": 70})
            all_b = await repo.list_baselines()
            assert len(all_b) == 1
            assert all_b[0].values["hr"] == 70.0

    run(scenario())


def test_set_baseline_coerces_ints_to_float(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            b = await repo.set_baseline("B-01", {"hr": 65, "spo2": 98, "sbp": 112, "resp": 14, "temp": 37})
            assert all(isinstance(v, float) for v in b.values.values())
            stored = await repo.get_baseline("B-01")
            assert all(isinstance(v, float) for v in stored.values.values())

    run(scenario())


@pytest.mark.parametrize("missing", list(BASELINE))
def test_set_baseline_missing_vital_raises(open_repo, db_path, missing):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            values = {k: v for k, v in BASELINE.items() if k != missing}
            with pytest.raises(ValueError):
                await repo.set_baseline("B-01", values)
            assert await repo.get_astronaut("B-01") is None

    run(scenario())


def test_list_baselines_ordered_and_get_unknown(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await repo.set_baseline("Z", BASELINE)
            await repo.set_baseline("A", BASELINE)
            assert [b.astronaut_id for b in await repo.list_baselines()] == ["A", "Z"]
            assert await repo.get_baseline("nobody") is None

    run(scenario())


# ------------------------------------------------------------------ readings
def test_insert_reading_creates_astronaut_and_sets_last_seen(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            rid = await repo.insert_reading("A-01", 1000.5, "device", FULL, name="Ares", msg_id="m1")
            assert isinstance(rid, int) and rid > 0
            a = await repo.get_astronaut("A-01")
            assert a.name == "Ares"
            assert a.last_seen == 1000.5

    run(scenario())


def test_insert_reading_without_name_uses_id_then_rename(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await repo.insert_reading("A-01", 1.0, "server", FULL)
            assert (await repo.get_astronaut("A-01")).name == "A-01"
            await repo.insert_reading("A-01", 2.0, "server", FULL, name="Ares")
            assert (await repo.get_astronaut("A-01")).name == "Ares"
            await repo.insert_reading("A-01", 3.0, "server", FULL)
            assert (await repo.get_astronaut("A-01")).name == "Ares"

    run(scenario())


def test_last_seen_never_goes_backwards(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await repo.insert_reading("A-01", 200.0, "device", FULL)
            await repo.insert_reading("A-01", 100.0, "device", FULL)  # late / out-of-order reading
            assert (await repo.get_astronaut("A-01")).last_seen == 200.0
            await repo.insert_reading("A-01", 300.0, "device", FULL)
            assert (await repo.get_astronaut("A-01")).last_seen == 300.0

    run(scenario())


def test_insert_reading_bad_ts_source_rolls_back(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            with pytest.raises(DatabaseError):
                await repo.insert_reading("A-01", 1.0, "gps", FULL, name="Ares")
            assert await repo.get_astronaut("A-01") is None

    run(scenario())


def test_insert_reading_bad_id_rejected(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            with pytest.raises(DatabaseError):
                await repo.insert_reading("bad id", 1.0, "device", FULL)

    run(scenario())


def test_null_and_missing_vitals_are_omitted(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await add(repo, make_ml, "A-01", 1.0, vitals={"hr": 80.0, "spo2": None})
            rec = await repo.latest("A-01")
            assert rec.vitals == {"hr": 80.0}

    run(scenario())


# ------------------------------------------------------------------ triage events
def test_insert_triage_event_roundtrip(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (db, repo):
            rid = await repo.insert_reading("A-01", 10.0, "device", FULL, name="Ares")
            ml = make_ml(2, status="prediction", source="ml", mode="ml", prob=0.83, model_version="gru_v1")
            tid = await repo.insert_triage_event(rid, "A-01", 10.0, ml, context={"v": 1, "nota": "Atención"})
            assert isinstance(tid, int) and tid > 0
            rec = await repo.latest("A-01")
            assert isinstance(rec, TriageRecord)
            assert rec.reading_id == rid
            assert rec.astronaut_id == "A-01"
            assert rec.name == "Ares"
            assert rec.ts == 10.0
            assert rec.ts_source == "device"
            assert rec.vitals == FULL
            assert rec.level == 2
            assert rec.source == "ml"
            assert rec.ml == ml
            DashboardMl.model_validate(rec.ml)
            row = await db.fetchone("SELECT * FROM triage_events WHERE id = ?", (tid,))
            assert row["status"] == "prediction"
            assert row["level_name"] == "Atención inmediata"
            assert row["model_version"] == "gru_v1"
            assert row["prob"] == 0.83
            assert "Atención" in row["ml_json"]  # stored as UTF-8, not \u escapes
            assert row["context_json"] is not None

    run(scenario())


STATUSES = ("prediction", "warming_up", "skipped", "error", "unavailable", "low_confidence")


@pytest.mark.parametrize("status", STATUSES)
def test_insert_triage_event_every_status(open_repo, db_path, make_ml, status):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            rid = await repo.insert_reading("A-01", 1.0, "device", FULL)
            await repo.insert_triage_event(rid, "A-01", 1.0, make_ml(0, status=status))
            assert (await repo.latest("A-01")).ml["status"] == status

    run(scenario())


@pytest.mark.parametrize("status", ["bogus", "ok", ""])
def test_insert_triage_event_bad_status_rejected(open_repo, db_path, make_ml, status):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            rid = await repo.insert_reading("A-01", 1.0, "device", FULL)
            with pytest.raises(DatabaseError):
                await repo.insert_triage_event(rid, "A-01", 1.0, make_ml(0, status=status))
            assert await repo.latest("A-01") is None

    run(scenario())


def test_insert_triage_event_unknown_reading_rejected(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await repo.upsert_astronaut("A-01")
            with pytest.raises(DatabaseError):
                await repo.insert_triage_event(424242, "A-01", 1.0, make_ml(0))

    run(scenario())


# ------------------------------------------------------------------ latest / history / latest_all
def test_latest_unknown_and_untriaged(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            assert await repo.latest("nobody") is None
            await repo.insert_reading("A-01", 1.0, "device", FULL)  # no triage event yet
            assert await repo.latest("A-01") is None

    run(scenario())


def test_latest_is_highest_ts_then_highest_id(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await add(repo, make_ml, "A-01", 5.0, level=0)
            await add(repo, make_ml, "A-01", 9.0, level=1)
            await add(repo, make_ml, "A-01", 7.0, level=2)  # older ts inserted last
            assert (await repo.latest("A-01")).ts == 9.0
            tie = await add(repo, make_ml, "A-01", 9.0, level=2)  # same ts, newer id wins
            rec = await repo.latest("A-01")
            assert rec.reading_id == tie and rec.level == 2

    run(scenario())


def test_history_oldest_first_and_limit(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            for ts in (3.0, 1.0, 5.0, 2.0, 4.0):
                await add(repo, make_ml, "A-01", ts)
            full = [r.ts for r in await repo.history("A-01")]
            last3 = [r.ts for r in await repo.history("A-01", limit=3)]
            one = [r.ts for r in await repo.history("A-01", limit=1)]
            big = [r.ts for r in await repo.history("A-01", limit=1000)]
            return full, last3, one, big

    full, last3, one, big = run(scenario())
    assert full == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert last3 == [3.0, 4.0, 5.0]  # the most recent 3, oldest first
    assert one == [5.0]
    assert big == full


def test_history_default_limit_is_100(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            for ts in range(1, 106):
                await add(repo, make_ml, "A-01", float(ts))
            return [r.ts for r in await repo.history("A-01")]

    got = run(scenario())
    assert len(got) == 100
    assert got[0] == 6.0 and got[-1] == 105.0


def test_history_only_own_triaged_readings(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await add(repo, make_ml, "A-01", 1.0)
            await add(repo, make_ml, "B-02", 2.0)
            await repo.insert_reading("A-01", 3.0, "device", FULL)  # untriaged
            hist = await repo.history("A-01")
            assert [(r.astronaut_id, r.ts) for r in hist] == [("A-01", 1.0)]
            assert await repo.history("nobody") == []

    run(scenario())


@pytest.mark.parametrize("limit", [0, -1])
def test_history_rejects_limit_below_one(open_repo, db_path, limit):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            with pytest.raises(ValueError):
                await repo.history("A-01", limit=limit)

    run(scenario())


def test_latest_all_one_row_per_astronaut(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await add(repo, make_ml, "B-02", 10.0, level=0, name="Bea")
            await add(repo, make_ml, "A-01", 1.0, level=0, name="Ares")
            await add(repo, make_ml, "A-01", 3.0, level=2)
            await add(repo, make_ml, "A-01", 2.0, level=1)
            await add(repo, make_ml, "B-02", 20.0, level=1)
            await add(repo, make_ml, "B-02", 20.0, level=2)  # same ts tie -> newest id
            await repo.set_baseline("C-03", BASELINE)  # astronaut without readings
            await repo.insert_reading("D-04", 1.0, "device", FULL)  # reading without triage
            return await repo.latest_all()

    recs = run(scenario())
    assert [r.astronaut_id for r in recs] == ["A-01", "B-02"]
    a, b = recs
    assert (a.ts, a.level, a.name) == (3.0, 2, "Ares")
    assert (b.ts, b.level, b.name) == (20.0, 2, "Bea")


def test_latest_all_skips_untriaged_latest_reading(open_repo, db_path, make_ml):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            await add(repo, make_ml, "A-01", 1.0, level=1)
            await repo.insert_reading("A-01", 2.0, "device", FULL)  # newer, not triaged yet
            return await repo.latest_all()

    recs = run(scenario())
    assert len(recs) == 1
    assert recs[0].ts == 1.0 and recs[0].level == 1


def test_latest_all_empty(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (_, repo):
            return await repo.latest_all()

    assert run(scenario()) == []


def test_data_survives_reopen(open_repo, db_path, make_ml):
    async def write():
        async with open_repo(db_path) as (_, repo):
            await add(repo, make_ml, "A-01", 1.0, name="Ares")
            await repo.set_baseline("A-01", BASELINE)

    async def read():
        async with open_repo(db_path) as (_, repo):
            return await repo.latest("A-01"), await repo.get_baseline("A-01")

    run(write())
    rec, base = run(read())
    assert rec.name == "Ares" and rec.ts == 1.0
    assert base.values == BASELINE
