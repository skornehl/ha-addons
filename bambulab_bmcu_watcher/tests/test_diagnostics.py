import json
import os

from bmcu_watcher.diagnostics import Diagnostics
from bmcu_watcher.redact import Redactor

DAY = 1_764_500_000.0  # 2025-11-30 UTC


class Clock:
    def __init__(self, now: float = DAY) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_events_are_written_and_redacted(tmp_path):
    diag = Diagnostics(Redactor(["ab12cd34"], ["01P00A123456789"]), tmp_path, clock=Clock())
    diag.event("dispatch", body={"url": "https://x/y?sig=1", "note": "code ab12cd34"})
    (file,) = tmp_path.glob("*.jsonl")
    (record,) = read(file)
    assert record["kind"] == "dispatch"
    assert record["body"]["url"] == "https://***"
    assert "ab12cd34" not in file.read_text()


def test_messages_only_written_inside_capture_window(tmp_path):
    clock = Clock()
    diag = Diagnostics(Redactor(), tmp_path, clock=clock)
    diag.message("report", {"n": 1})
    diag.message("report", {"n": 2})
    assert not list(tmp_path.glob("*.jsonl"))
    diag.capture("test", seconds=10)
    diag.message("report", {"n": 3})
    clock.now += 11
    diag.message("report", {"n": 4})
    (file,) = tmp_path.glob("*.jsonl")
    kinds = [(r["kind"], r.get("payload", {}).get("n")) for r in read(file)]
    assert kinds == [("capture_start", None), ("msg", 1), ("msg", 2), ("msg", 3)]


def test_size_cap_skips_raw_messages_but_keeps_events(tmp_path):
    diag = Diagnostics(Redactor(), tmp_path, max_file_bytes=200, clock=Clock())
    diag.capture("test")
    for i in range(20):
        diag.message("report", {"n": i, "pad": "x" * 20})
    diag.event("bmcu_error")
    (file,) = tmp_path.glob("*.jsonl")
    records = read(file)
    assert records[-1]["kind"] == "bmcu_error"
    assert sum(r["kind"] == "msg" for r in records) < 20


def test_prune_removes_old_files(tmp_path):
    for name in ("2025-11-20.jsonl", "2025-11-29.jsonl", "notes.jsonl"):
        (tmp_path / name).write_text("{}\n")
    Diagnostics(Redactor(), tmp_path, clock=Clock()).prune()
    assert sorted(os.listdir(tmp_path)) == ["2025-11-29.jsonl", "notes.jsonl"]


def test_unwritable_directory_does_not_raise(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    Diagnostics(Redactor(), blocker / "sub", clock=Clock()).event("x")
