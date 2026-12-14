"""Tests for the stdlib-only tool bodies in :mod:`moka_code.worker`."""

import asyncio

import pytest

from moka_code.worker import (
    ToolError,
    bash,
    bash_sync,
    edit,
    read,
    write,
)


def _run(coro):
    return asyncio.run(coro)


# --- read ------------------------------------------------------------------

def test_read_offset_limit_and_line_numbers(tmp_path):
    (tmp_path / "f.txt").write_text("one\ntwo\nthree\nfour\n")

    assert read("f.txt", cwd=tmp_path, offset=1, limit=2) == "two\nthree\n"
    assert read(
        "f.txt", cwd=tmp_path, offset=1, limit=2, include_line_numbers=True
    ) == "     2\ttwo\n     3\tthree\n"


def test_read_rejects_invalid_offset(tmp_path):
    (tmp_path / "f.txt").write_text("content")

    with pytest.raises(ToolError, match="Invalid offset"):
        read("f.txt", cwd=tmp_path, offset=-1)


def test_read_marks_character_truncation(tmp_path):
    (tmp_path / "f.txt").write_text("abcdefgh")

    result = read("f.txt", cwd=tmp_path, max_chars=3)

    assert result.startswith("abc\n[truncated:")


def test_read_supports_absolute_paths(tmp_path):
    (tmp_path / "f.txt").write_text("abs")

    assert read(str(tmp_path / "f.txt"), cwd="/") == "abs"


# --- write -----------------------------------------------------------------

def test_write_creates_parents(tmp_path):
    message = write("nested/f.txt", "data", cwd=tmp_path)

    assert "[OK]" in message
    assert (tmp_path / "nested" / "f.txt").read_text() == "data"


def test_write_replaces_the_file_whole_or_not_at_all(tmp_path, monkeypatch):
    """The content goes to a temporary file renamed over the target: a write
    that fails part way leaves the old file, and no temporary file."""
    import os
    target = tmp_path / "f.txt"
    target.write_text("old")

    def broken(fd):
        raise OSError("disk full")
    monkeypatch.setattr(os, "fsync", broken)

    with pytest.raises(ToolError):
        write("f.txt", "new", cwd=tmp_path)
    assert target.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["f.txt"]


def test_write_keeps_the_permissions_and_the_symlink(tmp_path):
    script = tmp_path / "run.sh"
    script.write_text("echo a\n")
    script.chmod(0o751)
    (tmp_path / "link.sh").symlink_to("run.sh")

    write("link.sh", "echo b\n", cwd=tmp_path)

    assert (tmp_path / "link.sh").is_symlink()
    assert script.read_text() == "echo b\n"
    assert script.stat().st_mode & 0o777 == 0o751


def test_write_keeps_a_crlf_file_crlf(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"a\r\nb\r\n")

    write("f.txt", "x\ny\n", cwd=tmp_path)

    assert (tmp_path / "f.txt").read_bytes() == b"x\r\ny\r\n"


def test_write_writes_a_new_file_as_given(tmp_path):
    write("f.txt", "a\r\nb\n", cwd=tmp_path)

    assert (tmp_path / "f.txt").read_bytes() == b"a\r\nb\n"


# --- edit ------------------------------------------------------------------

def test_edit_keeps_a_crlf_file_crlf(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"a\r\nb\r\nc\r\n")

    message = edit("f.txt", "a\nb", "A\nB\nB2", cwd=tmp_path)

    assert message.startswith("[OK]")
    assert (tmp_path / "f.txt").read_bytes() == b"A\r\nB\r\nB2\r\nc\r\n"


def test_edit_leaves_the_untouched_lines_of_a_mixed_file_as_they_are(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"a\r\nb\nc\n")

    message = edit("f.txt", "b", "B", cwd=tmp_path)

    assert message.startswith("[OK]")
    assert (tmp_path / "f.txt").read_bytes() == b"a\r\nB\nc\n"


def test_edit_round_trip(tmp_path):
    (tmp_path / "f.py").write_text("def foo():\n    pass\n")

    message = edit("f.py", "    pass", "    return 42", cwd=tmp_path)

    assert message.startswith("[OK]")
    assert "return 42" in (tmp_path / "f.py").read_text()


def test_edit_reports_missing_block(tmp_path):
    (tmp_path / "f.py").write_text("hello\n")

    message = edit("f.py", "nope", "yes", cwd=tmp_path)

    assert message.startswith("[ERROR]")


def test_edit_rejects_oversized_replacement(tmp_path):
    (tmp_path / "f.py").write_text("old\n")

    with pytest.raises(ToolError, match="too large"):
        edit("f.py", "old", "x" * 100_001, cwd=tmp_path)


# --- bash ------------------------------------------------------------------

def test_bash_formats_output(tmp_path):
    out = _run(bash("echo hi", cwd=tmp_path))

    assert "hi" in out
    assert "[exit:0]" in out


def test_bash_sync_formats_output(tmp_path):
    assert "hi" in bash_sync("echo hi", cwd=tmp_path)


def test_bash_timeout_cleans_up(tmp_path):
    with pytest.raises(ToolError, match="timed out"):
        _run(bash("sleep 30", cwd=tmp_path, timeout=1))


def test_bash_keeps_the_output_written_just_before_exit(tmp_path):
    """The output pumps must drain after the process exits: with many commands
    in flight, buffered output used to be dropped (ISSUES H6). Only fails on a
    loaded machine; run it under CPU load to see the old behaviour."""
    async def many():
        return await asyncio.gather(*[
            bash("printf 'a\\nb\\nc\\n'; echo err >&2", cwd=tmp_path) for _ in range(150)
        ])

    for result in _run(many()):
        assert "a\nb\nc" in result and "err" in result



def test_bash_never_reads_mokas_own_input(tmp_path):
    """A command that reads its input gets none, not moka's (under ``serve``
    the command pipe: a reading command ate mokaccino's approvals)."""
    import subprocess
    import sys
    script = (
        "import asyncio, sys\n"
        "from moka_code.worker import bash, bash_sync\n"
        "print(asyncio.run(bash('cat; echo end', cwd='.', timeout=10)))\n"
        "print(bash_sync('cat; echo end', cwd='.', timeout=10))\n"
        "print('left:', sys.stdin.readline().strip())\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script], cwd=tmp_path, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True,
                             env={**__import__("os").environ, "PYTHONPATH": str(__import__("pathlib").Path(__file__).parents[1])})
    # Written up front: a command that read moka's input would take it.
    child.stdin.write("mokas own line\n")
    child.stdin.flush()
    out, _ = child.communicate(timeout=30)
    assert out.count("end") == 2
    assert "mokas own line" not in out.replace("left: mokas own line", "")
    assert "left: mokas own line" in out


def test_bash_timeout_of_zero_or_less_means_no_limit(tmp_path):
    for no_limit in (0, -1):
        assert "ok" in _run(bash("sleep 0.3; echo ok", cwd=tmp_path, timeout=no_limit))
        assert "ok" in bash_sync("sleep 0.3; echo ok", cwd=tmp_path, timeout=no_limit)
