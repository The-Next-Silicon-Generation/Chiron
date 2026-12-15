"""RETIRED (T001 I4): the ml_worker/ AutoGluon service was deleted (H1, D7, D31).

These tests imported ml_worker/ml_service.py, which no longer exists. The predictive model now lives
in vitals_ml/ and is tested by its own suite (vitals_ml/tests, D10); the backend side of the ML link is
covered by tests/test_ml_client.py and the static infra checks in tests/test_infra_static.py.
This file only exists until it is deleted from git (`git rm tests/test_ml_service.py`); it contains no tests.
"""
