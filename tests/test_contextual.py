"""app/adapters/contextual.py — contextual model port + no-op stub (T001 I2, D4: stub only).

The stub must never call anything and never return a verdict; the lifespan wires it on
app.state.contextual (also outside the lifespan).
"""

import asyncio
import inspect

from app.adapters.contextual import ContextualModel, NoopContextual
from app.main import create_app
from app.services.news2 import score
from app.services.triage import full_context, triage

VITALS = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}


def _context() -> dict:
    news2 = score(VITALS)
    result = triage(VITALS, news2, None, connected=False, pong_model_version=None)
    return full_context("A-01", 1731672000.0, VITALS, None, result)


def test_noop_returns_none_for_full_context():
    assert asyncio.run(NoopContextual().evaluate(_context())) is None


def test_noop_returns_none_for_any_dict():
    stub = NoopContextual()
    for ctx in ({}, {"version": 1}, {"anything": [1, 2, 3]}):
        assert asyncio.run(stub.evaluate(ctx)) is None


def test_noop_does_not_mutate_context():
    ctx = _context()
    before = repr(ctx)
    asyncio.run(NoopContextual().evaluate(ctx))
    assert repr(ctx) == before


def test_noop_implements_the_port():
    stub: ContextualModel = NoopContextual()
    assert inspect.iscoroutinefunction(stub.evaluate)
    assert list(inspect.signature(stub.evaluate).parameters) == ["context"]


def test_app_state_has_noop_outside_lifespan(settings):
    assert isinstance(create_app(settings).state.contextual, NoopContextual)


def test_app_state_has_noop_inside_lifespan(client):
    assert isinstance(client.app.state.contextual, NoopContextual)
