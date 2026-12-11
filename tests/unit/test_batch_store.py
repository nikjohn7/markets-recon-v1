import pytest

from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobStore


@pytest.mark.parametrize("workers", [0, -1, True, False, 1.5, "2"])
def test_invalid_workers_leave_attempt_history_unchanged(tmp_path, workers):
    store = JobStore(tmp_path / "job")
    with store.writer() as writer:
        writer.initialize()
        previous = writer.begin_attempt("unit", "1" * 64, workers=2)
        with pytest.raises(BatchError, match="Workers must be a positive integer"):
            writer.begin_attempt("unit", "1" * 64, workers=workers)
        assert store.attempts() == (previous,)


@pytest.mark.parametrize("workers", [None, 1, 3])
def test_attempt_workers_round_trip(tmp_path, workers):
    store = JobStore(tmp_path / "job")
    with store.writer() as writer:
        writer.initialize()
        attempt = writer.begin_attempt("unit", "1" * 64, workers=workers)
        finished = writer.finish_attempt(attempt.attempt_id, "completed")
    assert store.read_attempt(attempt.attempt_id) == finished
    assert finished.workers == workers
