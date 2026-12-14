"""Settings for every test: nothing here imports eco."""
import pytest


@pytest.fixture(autouse=True)
def _no_ei_gap_log(monkeypatch):
    """%ei's gap log (eco.ei_gaps) stays off: no test writes to the user's
    ~/.eco/ei_gaps.jsonl or makes an extra (fake) model call for it.
    tests/test_ei_gaps.py turns it on with a path of its own."""
    monkeypatch.setenv("ECO_EI_GAP_LOG", "off")


@pytest.fixture(autouse=True)
def _no_ei_shared_folder(monkeypatch):
    """%ei never reads or publishes to the beamline's shared folder
    (eco.ei_shared.DEFAULT_SHARED_DIR) from a test; tests/test_ei_shared.py
    gives it a folder of its own."""
    monkeypatch.setenv("ECO_EI_SHARED_DIR", "off")
