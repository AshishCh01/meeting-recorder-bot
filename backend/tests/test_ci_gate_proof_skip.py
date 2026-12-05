import pytest


@pytest.mark.skip(reason="Phase 1 Q-08 CI skip-gate proof")
def test_ci_gate_rejects_skipped_tests():
    assert True
