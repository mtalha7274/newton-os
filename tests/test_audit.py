import json

from daemon.audit import read_recent, record


def test_record_appends_and_never_rewrites(tmp_path):
    path = tmp_path / "audit.log"

    record("ls -la", exit_code=0, risk="safe", path=path)
    record("pacman -S vim", exit_code=0, risk="modifying", reason="user asked", path=path)

    lines = path.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["command"] == "ls -la"
    assert json.loads(lines[1])["reason"] == "user asked"


def test_log_file_is_private(tmp_path):
    path = tmp_path / "audit.log"

    record("ls", exit_code=0, path=path)

    assert path.stat().st_mode & 0o777 == 0o600


def test_read_recent_returns_tail_in_order(tmp_path):
    path = tmp_path / "audit.log"
    for i in range(5):
        record(f"cmd-{i}", exit_code=0, path=path)

    entries = read_recent(limit=2, path=path)

    assert [e["command"] for e in entries] == ["cmd-3", "cmd-4"]


def test_read_recent_skips_corrupt_lines(tmp_path):
    path = tmp_path / "audit.log"
    record("good", exit_code=0, path=path)
    with path.open("a") as fh:
        fh.write("{not json\n")

    assert [e["command"] for e in read_recent(path=path)] == ["good"]


def test_read_recent_on_missing_file(tmp_path):
    assert read_recent(path=tmp_path / "nothing.log") == []
