"""Explicit, isolated recording destinations for existing unittest cases."""
import tempfile
import unittest
from pathlib import Path

from marketsrecon.recording import RecordingContext


class RecordingTestCase(unittest.TestCase):
    def synthetic_file(self, name: str) -> Path:
        path = self.recording_context.record_dir.parent / name
        path.write_bytes(b"%PDF synthetic model input")
        return path

    @property
    def recording_context(self):
        if not hasattr(self, "_recording_context"):
            scratch = tempfile.TemporaryDirectory(prefix="marketsrecon-recording-test-")
            self.addCleanup(scratch.cleanup)
            self._recording_context = RecordingContext("unit", Path(scratch.name) / "model-records", "unit")
        return self._recording_context
