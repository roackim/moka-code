"""``moka list`` / ``moka prompt`` (plans/headless.md): no TUI, nothing waits
for a person, an unknown name is an error, never a fallback."""

import asyncio
import io
import json
import os
import signal

import pytest

from moka_code import headless, settings
from moka_code.harness import events
from moka_code.harness.endpoint import Chunk, ToolCallPiece
from moka_code.harness.harness import build_harness
from moka_code.harness.providers import LlamaCpp
from moka_code.harness.roles import Role

from conftest import wait_until


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Run ``moka <args>`` in an empty folder, without the startup seeding
    (it would add a sandbox to the suite's shared config)."""
    from moka_code.main import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("moka_code.startup.prepare", lambda workspace: [])

    def run(*args):
        monkeypatch.setattr("sys.argv", ["moka", *args])
        return main()

    return run


def _calls(*calls):
    return Chunk(tool_calls=[ToolCallPiece(index=i, id=call_id, name=name, arguments=json.dumps(args))
                             for i, (call_id, name, args) in enumerate(calls)])


def _harness(tmp_path, tools, replies):
    """A headless harness whose model answers ``replies[n]`` to its n-th request."""
    harness = build_harness(str(tmp_path), None, None, role=Role(name="t", tools=tools),
                            endpoint=LlamaCpp(name="t"), hidden_tools=frozenset({"ask"}))
    requests = []

    async def completion(messages, tools=None):
        requests.append((messages, tools))
        reply = replies[min(len(requests), len(replies)) - 1]
        for chunk in reply if isinstance(reply, list) else [reply]:
            yield chunk

    harness.endpoint.stream = completion
    return harness, requests


def _run(harness, task, mode="final"):
    out = io.StringIO()
    code = asyncio.run(headless.drive_prompt(harness, task, headless._Printer(mode, out)))
    return code, out.getvalue()


# -- moka prompt: the turn --------------------------------------------------------

def test_final_prints_every_model_message_and_nothing_else(tmp_path):
    harness, _ = _harness(tmp_path, {"bash": "yes"}, [
        [Chunk(reasoning="hmm"), Chunk(text="I'll look."), _calls(("c1", "bash", {"command": "echo hi"}))],
        Chunk(text="Done: it said hi."),
    ])
    code, out = _run(harness, "go")
    assert code == 0
    assert out == "I'll look.\n\nDone: it said hi.\n"


def test_all_tags_thinking_calls_and_results(tmp_path):
    harness, _ = _harness(tmp_path, {"bash": "yes"}, [
        [Chunk(reasoning="check it"), Chunk(text="I'll look."),
         _calls(("c1", "bash", {"command": "echo hi; exit 3"}))],
        Chunk(text="It failed."),
    ])
    code, out = _run(harness, "go", "all")
    assert code == 0
    assert out == ("[thinking]\ncheck it\n\nI'll look.\n\n"
                   "[bash] echo hi; exit 3\n[bash → exit 3]\n[stdout]\nhi\n\nIt failed.\n")


def test_events_are_versioned_json_lines(tmp_path):
    harness, _ = _harness(tmp_path, {}, [Chunk(text="ok")])
    code, out = _run(harness, "go", "events")
    lines = [json.loads(line) for line in out.splitlines()]
    assert code == 0
    assert all(line["v"] == events.SCHEMA_VERSION for line in lines)
    assert {"type": "Token", "text": "ok", "v": 1} in lines
    assert [line["type"] for line in lines[-2:]] == ["Done", "TurnEnded"]
    assert lines[-1]["outcome"] == "done"


def test_a_tool_set_to_ask_is_denied_and_the_ask_tool_is_hidden(tmp_path):
    harness, requests = _harness(tmp_path, {"bash": "ask", "ask": "yes"}, [
        _calls(("c1", "bash", {"command": "touch made"})),
        Chunk(text="Could not run it."),
    ])
    code, out = _run(harness, "go")
    assert code == 0 and out == "Could not run it.\n"
    assert not (tmp_path / "made").exists()
    [tool] = [m for m in harness.history if m.get("role") == "tool"]
    assert "TOOL DENIED" in tool["content"] and headless.NO_APPROVER in tool["content"]
    offered = [schema["function"]["name"] for schema in requests[0][1]]
    assert offered == ["bash"]


def test_background_commands_are_waited_for_and_their_note_continues(tmp_path):
    harness, requests = _harness(tmp_path, {"bash": "yes"}, [
        _calls(("c1", "bash", {"command": "sleep 0.3; echo built", "background": True})),
        Chunk(text="Started."),
        Chunk(text="Built."),
    ])
    code, out = _run(harness, "go")
    assert code == 0
    assert out == "Started.\n\nBuilt.\n"
    assert "built" in requests[-1][0][-1]["content"]
    assert not harness.background_running()


def test_a_failed_turn_exits_1(tmp_path):
    harness, _ = _harness(tmp_path, {}, [Chunk(text="x")])

    async def broken(messages, tools=None):
        raise RuntimeError("server down")
        yield

    harness.endpoint.stream = broken
    code, _ = _run(harness, "go")
    assert code == 1


def test_sigterm_stops_the_turn_kills_the_command_and_keeps_a_valid_history(tmp_path):
    harness, _ = _harness(tmp_path, {"bash": "yes"}, [
        _calls(("c1", "bash", {"command": "echo $$ > pid; exec sleep 30"})),
    ])

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.call_later(0.8, os.kill, os.getpid(), signal.SIGTERM)
        return await headless.drive_prompt(harness, "go", headless._Printer("final", io.StringIO()))

    assert asyncio.run(scenario()) == 143
    pid = int((tmp_path / "pid").read_text())

    def gone():         # killed: no process, or a zombie not reaped yet
        try:
            with open(f"/proc/{pid}/stat") as stat:
                return stat.read().rsplit(")", 1)[1].split()[0] == "Z"
        except FileNotFoundError:
            return True

    asyncio.run(wait_until(gone))
    [tool] = [m for m in harness.history if m.get("role") == "tool"]
    assert "CANCELLED" in tool["content"]


# -- moka prompt: choices ----------------------------------------------------------

def test_role_comes_from_the_flag_then_the_loaded_file(monkeypatch):
    monkeypatch.setattr(settings.config, "last_role", None)
    assert headless.resolve_role("chat", "agent", "run.json").name == "chat"
    assert headless.resolve_role(None, "chat", "run.json").name == "chat"
    assert headless.resolve_role(None, None, None).name == "agent"


@pytest.mark.parametrize("flag, loaded, last, source", [
    ("ghost", None, None, "--role"),
    (None, "ghost", None, "run.json"),
    (None, None, "ghost", "state.toml"),
])
def test_an_unknown_role_is_an_error_from_any_source(monkeypatch, flag, loaded, last, source):
    monkeypatch.setattr(settings.config, "last_role", last)
    with pytest.raises(headless.SetupError, match=f'unknown role "ghost" \\(from {source}\\)'):
        headless.resolve_role(flag, loaded, "run.json")


def _catalog(monkeypatch, servers, last=None, models=None):
    monkeypatch.setattr(settings.config, "servers",
                        {name: {"type": "llamacpp", "base_url": "http://x"} for name in servers})
    monkeypatch.setattr(settings.config, "active_server", last)
    monkeypatch.setattr(settings.config, "model_selection", dict(models or {}))
    monkeypatch.setattr(settings.config, "models_by_server", {
        name: [{"id": m, "efforts": ["low", "high"]} for m in ids] for name, ids in servers.items()})

    async def refresh(names=None):
        pass

    monkeypatch.setattr("moka_code.harness.endpoint.refresh_catalog", refresh)


def test_model_alone_takes_the_last_server_else_the_first_that_lists_it(monkeypatch):
    _catalog(monkeypatch, {"a": ["m1"], "b": ["m1", "m2"]}, last="b")
    assert asyncio.run(headless.resolve_model(None, "m1")) == ("b", "m1")
    assert asyncio.run(headless.resolve_model(None, "m2")) == ("b", "m2")
    _catalog(monkeypatch, {"a": ["m1"], "b": ["m2"]}, last="a")
    assert asyncio.run(headless.resolve_model(None, "m2")) == ("b", "m2")
    with pytest.raises(headless.SetupError, match='unknown model "m3"'):
        asyncio.run(headless.resolve_model(None, "m3"))


def test_server_alone_takes_its_last_model_or_asks_for_one(monkeypatch):
    _catalog(monkeypatch, {"a": ["m1"], "b": ["m2"]}, last="a", models={"b": "m2"})
    assert asyncio.run(headless.resolve_model("b", None)) == ("b", "m2")
    with pytest.raises(headless.SetupError, match='no model chosen yet on server "a"'):
        asyncio.run(headless.resolve_model("a", None))
    with pytest.raises(headless.SetupError, match='unknown server "c" \\(from --server\\)'):
        asyncio.run(headless.resolve_model("c", None))


def test_a_saved_model_the_server_no_longer_lists_is_an_error(monkeypatch):
    _catalog(monkeypatch, {"a": ["m1"]}, last="a", models={"a": "gone"})
    with pytest.raises(headless.SetupError, match='unknown model "gone" .*\\(from state.toml\\)'):
        asyncio.run(headless.resolve_model(None, None))


def test_effort_is_checked_against_the_model_levels(monkeypatch):
    _catalog(monkeypatch, {"a": ["m1"]})
    monkeypatch.setattr(settings.config, "efforts", {"a": {"m1": "high"}})
    assert headless.resolve_effort("a", "m1", None) == "high"
    assert headless.resolve_effort("a", "m1", "low") == "low"
    with pytest.raises(headless.SetupError, match="levels: low, high"):
        headless.resolve_effort("a", "m1", "turbo")


def test_a_role_that_requires_a_sandbox_refuses_the_host(tmp_path):
    role = Role(name="locked", require_sandbox=True)
    with pytest.raises(headless.SetupError, match='role "locked" requires a sandbox'):
        headless.resolve_sandbox(None, True, str(tmp_path), role)


# -- the command line ------------------------------------------------------------

def test_a_missing_load_file_is_exit_2(cli, capsys):
    assert cli("prompt", "hi", "--load", "nope.json") == 2
    assert "--load nope.json: no such file" in capsys.readouterr().err


def test_list_roles_prints_one_name_per_line(cli, capsys):
    assert cli("list", "roles") == 0
    assert {"agent", "chat"} <= set(capsys.readouterr().out.split())


def test_call_line_shows_the_main_argument():
    assert headless.call_line("read", '{"path": "a.py"}') == "[read] a.py"
    assert headless.call_line("x__y", '{"q": 1}') == '[x__y] {"q":1}'


def test_check_reports_each_problem_with_its_file(tmp_path):
    """``moka check`` in its own config folder: a fresh one is created and
    clean; each broken file is named relative to it."""
    import subprocess
    import sys

    config = tmp_path / "config"
    env = {**os.environ, "MOKA_CONFIG_DIR": str(config)}
    env.pop("NOPE_KEY", None)

    def check(*flags):
        done = subprocess.run([sys.executable, "-m", "moka_code.main", "check", *flags],
                              cwd=tmp_path, env=env, capture_output=True, text=True)
        return done.returncode, done.stdout

    code, out = check("--json")
    assert (code, json.loads(out)["ok"]) == (0, True)
    assert (config / "roles").is_dir()

    (config / "servers.toml").write_text('[servers.openrouter]\napi_key = "$NOPE_KEY"\n')
    (config / "roles" / "bad.toml").write_text("[tools]\nread = \"maybe\"\n")
    (config / "sandboxes" / "odd.toml").write_text('type = "zz"\n')
    (config / "ui.toml").write_text("nope = 1\n")
    code, out = check("--json")
    report = json.loads(out)
    assert code == 1 and report["ok"] is False
    files = {p["file"] for p in report["problems"]}
    assert files == {"ui.toml", "servers.toml", "roles/bad.toml", "sandboxes/odd.toml"}
    assert {"file": "servers.toml", "section": "servers.openrouter",
            "message": "[servers.openrouter].api_key: $NOPE_KEY is not set"} in report["problems"]
    # A problem with no table to blame has none.
    assert next(p for p in report["problems"] if p["file"] == "ui.toml")["section"] is None

    code, out = check()
    assert code == 1 and "servers.toml: [servers.openrouter].api_key: $NOPE_KEY is not set" in out


def test_check_names_a_projects_role_by_its_own_file(tmp_path):
    import subprocess
    import sys

    from moka_code import projects

    config = tmp_path / "config"
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, "MOKA_CONFIG_DIR": str(config)}
    key = projects.project_key(work)
    (config / "projects" / key / "roles").mkdir(parents=True)
    (config / "projects" / key / "roles" / "mine.toml").write_text("[tools]\nread = \"maybe\"\n")
    done = subprocess.run([sys.executable, "-m", "moka_code.main", "check", "--json"],
                          cwd=work, env=env, capture_output=True, text=True)
    files = {p["file"] for p in json.loads(done.stdout)["problems"]}
    assert files == {f"projects/{key}/roles/mine.toml"}


def test_project_gives_the_folder_and_makes_it_on_request(tmp_path):
    import subprocess
    import sys

    from moka_code import projects

    config = tmp_path / "config"
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, "MOKA_CONFIG_DIR": str(config)}

    def project(*flags):
        done = subprocess.run([sys.executable, "-m", "moka_code.main", "project", *flags],
                              cwd=work, env=env, capture_output=True, text=True)
        return done.returncode, done.stdout

    key = projects.project_key(work)
    folder = config / "projects" / key
    code, out = project("--json")
    assert code == 0
    assert json.loads(out) == {"key": key, "folder": str(folder), "path": str(work.resolve()), "exists": False,
                               "sandbox": None}
    assert not folder.exists()

    code, out = project("--create", "--json")
    assert json.loads(out)["exists"] is True
    assert f'path = "{work.resolve()}"' in (folder / "project.toml").read_text()

    (folder / "project.toml").write_text(f'path = "{work.resolve()}"\nactive = "box"\n')
    project("--create")
    assert 'active = "box"' in (folder / "project.toml").read_text()      # left as it is
    assert project() == (0, f"{folder}\n")
    assert json.loads(project("--json")[1])["sandbox"] == "box"


def test_project_sets_and_clears_its_active_sandbox(tmp_path):
    import subprocess
    import sys

    config = tmp_path / "config"
    work = tmp_path / "work"
    work.mkdir()
    (config / "sandboxes").mkdir(parents=True)
    (config / "sandboxes" / "wrapped.toml").write_text('type = "bubblewrap"\n')
    env = {**os.environ, "MOKA_CONFIG_DIR": str(config)}

    def project(*flags):
        done = subprocess.run([sys.executable, "-m", "moka_code.main", "project", "--json", *flags],
                              cwd=work, env=env, capture_output=True, text=True)
        return done.returncode, json.loads(done.stdout) if done.stdout else done.stderr

    code, info = project("--sandbox", "wrapped")
    assert code == 0 and info["sandbox"] == "wrapped" and info["exists"]
    code, why = project("--sandbox", "nope")
    assert code == 2 and 'unknown sandbox "nope"' in why
    assert project()[1]["sandbox"] == "wrapped"
    assert project("--no-sandbox")[1]["sandbox"] is None


def test_shell_runs_in_the_sandbox_or_says_why_not(tmp_path):
    """``moka shell``: the process becomes the sandbox's shell; no sandbox, an
    unknown one: exit 2, the reason on stderr."""
    import shutil
    import subprocess
    import sys

    config = tmp_path / "config"
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, "MOKA_CONFIG_DIR": str(config)}

    def shell(*flags, typed=""):
        return subprocess.run([sys.executable, "-m", "moka_code.main", "shell", *flags],
                              cwd=work, env=env, input=typed, capture_output=True, text=True)

    done = shell()
    assert done.returncode == 2 and "no sandbox: pass --sandbox NAME" in done.stderr
    done = shell("--sandbox", "nope")
    assert done.returncode == 2 and 'unknown sandbox "nope"' in done.stderr
    if not shutil.which("bwrap"):
        pytest.skip("no bubblewrap")
    (config / "sandboxes" / "wrapped.toml").write_text('type = "bubblewrap"\n')
    done = shell("--sandbox", "wrapped", typed='echo "$PWD $MOKA_TERMINAL"; exit 3\n')
    assert done.returncode == 3, done.stderr
    assert done.stdout.split()[0] == "/workspace"

    # One command, its output piped and its exit code moka's.
    (work / "seen.txt").write_text("here\n")
    done = shell("--sandbox", "wrapped", "--", "sh", "-c", 'cat seen.txt; echo "$PWD"; exit 4')
    assert done.returncode == 4, done.stderr
    assert done.stdout.split() == ["here", "/workspace"]
    # --keep has nothing to keep in bubblewrap: the same.
    done = shell("--sandbox", "wrapped", "--keep", "--", "cat", "seen.txt")
    assert (done.returncode, done.stdout) == (0, "here\n")
