"""Tests for the host-side sandbox launcher and JSONL client.

No real container is used: the integration tests run the actual ``worker.py``
as a local subprocess (the "trivial runtime" that speaks the protocol).
"""

import asyncio
import json
import sys
from datetime import datetime, timezone

import pytest

from conftest import wait_until
from moka_code import sandbox as sandbox_module
from moka_code.harness.tools import InProcessTransport, MinimalToolset
from moka_code.sandbox import (
    ContainerSpec,
    SandboxError,
    SandboxProcess,
    SandboxProcessError,
    SandboxTimeoutError,
    SandboxTransport,
    build_argv,
    build_command,
    containerfile_name,
    default_base_args,
    containerfile_starter,
    image_present,
    exec_argv,
    shared_container,
    run_build,
    runtime_available,
    worker_path,
)


def _run(coro):
    return asyncio.run(coro)


def _worker_command():
    return [sys.executable, str(worker_path())]


def test_spec_enabled_flag():
    assert ContainerSpec("none").enabled is False
    assert ContainerSpec("podman").enabled is True
    assert ContainerSpec(
        "podman", "img", network=True,
        run_args=("--userns=keep-id",), dockerfile="Containerfile",
    ).enabled is True


# --- build_argv ------------------------------------------------------------

def test_build_argv_none_runs_host_worker(tmp_path):
    argv = build_argv(ContainerSpec("none"), tmp_path)

    assert argv == [sys.executable, str(worker_path())]


def test_build_argv_podman_core_flags(tmp_path):
    argv = build_argv(ContainerSpec("podman", "img"), tmp_path, worker="/w/worker.py")

    assert argv[:3] == ["podman", "run", "-i"]
    assert "-t" not in argv
    assert "--rm" in argv
    assert "-w" in argv and "/workspace" in argv
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=all" in argv
    assert "no-new-privileges" in argv
    assert f"{tmp_path}:/workspace:Z" in argv
    assert "/w/worker.py:/opt/moka_worker.py:ro" in argv
    assert argv[-3:] == ["img", "python3", "/opt/moka_worker.py"]


def test_a_command_without_a_tty_is_piped(tmp_path):
    spec = ContainerSpec("podman", "img")
    assert build_argv(spec, tmp_path, command=["sh"])[:3] == ["podman", "run", "-it"]
    argv = build_argv(spec, tmp_path, command=["git", "status"], tty=False)
    assert argv[:3] == ["podman", "run", "-i"] and argv[-3:] == ["img", "git", "status"]


def test_a_shared_container_runs_as_the_tools_and_idles_out(tmp_path):
    spec = ContainerSpec("podman", "img")
    name, start = shared_container(spec, tmp_path)
    assert name.startswith("moka-")
    assert start[:5] == ["podman", "run", "-d", "--name", name]
    tools = build_argv(spec, tmp_path)
    for flag in ("--rm", "--read-only", "--cap-drop=all", "--network=none", f"{tmp_path}:/workspace:Z"):
        assert flag in start and flag in tools
    assert "while sleep 600" in start[-1]
    run = exec_argv(spec, name, ["git", "status"])
    assert run[:6] == ["podman", "exec", "-i", "-w", "/workspace", name]
    assert run[-2:] == ["git", "status"]
    assert "touch /tmp/.moka-used" in run[-4]                 # keeps it alive while it runs
    assert exec_argv(spec, name, ["sh"], tty=True)[2] == "-it"
    # The same sandbox and project: the same container.
    assert shared_container(spec, tmp_path)[0] == name
    # Another network, image or project: another one.
    assert shared_container(ContainerSpec("podman", "img", network=True), tmp_path)[0] != name
    assert shared_container(ContainerSpec("podman", "other"), tmp_path)[0] != name
    assert shared_container(spec, tmp_path / "x")[0] != name


def test_a_chats_worker_runs_in_the_shared_container(tmp_path, monkeypatch):
    """A container sandbox's worker is exec'd in the shared container, started
    first when none runs; a published port is the container's, once."""
    spec = ContainerSpec("podman", "img", run_args=("-p", "127.0.0.1:8100:8100"))
    started = []
    monkeypatch.setattr(sandbox_module, "start_shared", lambda runtime, name, start: started.append((name, start)))
    proc = SandboxProcess.from_spec(spec, tmp_path)
    name, start = shared_container(spec, tmp_path)
    assert proc.command[:6] == ["podman", "exec", "-i", "-w", "/workspace", name]
    assert proc.command[-2:] == ["python3", "/opt/moka_worker.py"]
    assert "-p" not in proc.command and "-p" in start
    assert proc.prepare() == proc.command                   # named when it starts
    assert started == [(name, start)]


def test_a_shared_container_is_labelled_with_its_project_and_sandbox(tmp_path):
    name, start = shared_container(ContainerSpec("podman", "img", name="gpu"), tmp_path)
    assert start[5:9] == ["--label", f"moka.workspace={tmp_path.resolve()}", "--label", "moka.sandbox=gpu"]


def test_build_argv_docker_default_image(tmp_path):
    argv = build_argv(ContainerSpec("docker"), tmp_path)

    assert argv[0] == "docker"
    assert "python:3.12-slim" in argv


def test_build_argv_bubblewrap(tmp_path):
    argv = build_argv(
        ContainerSpec("bubblewrap"), tmp_path, worker="/w/worker.py",
        interpreter="/usr/bin/python3",
    )

    assert argv[0] == "bwrap"
    assert "--unshare-net" in argv
    assert "--die-with-parent" in argv
    assert "--chdir" in argv and "/workspace" in argv
    # bwrap has an empty root, so /opt must be created before the worker bind.
    assert argv[argv.index("--dir") + 1] == "/opt"
    assert argv[-2:] == ["/usr/bin/python3", "/opt/moka_worker.py"]


def test_build_argv_bubblewrap_defaults_to_a_bound_interpreter(tmp_path):
    from pathlib import Path

    argv = build_argv(ContainerSpec("bubblewrap"), tmp_path, worker="/w/worker.py")

    expected = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
    # The interpreter must be inside the bound system dirs (or itself bound);
    # a venv/pixi sys.executable would not be, hence the preference.
    assert argv[-2] == expected


def test_build_argv_bubblewrap_binds_venv_interpreter(tmp_path):
    argv = build_argv(
        ContainerSpec("bubblewrap"), tmp_path, worker="/w/worker.py",
        interpreter="/home/u/.venv/bin/python",
    )

    assert argv.count("--ro-bind") >= 1
    assert "/home/u/.venv/bin/python" in argv
    assert argv[-2] == "/home/u/.venv/bin/python"


def test_build_argv_honors_network_and_run_args(tmp_path):
    spec = ContainerSpec(
        "podman", "img", network=True,
        run_args=("--userns=keep-id", "--env", "FOO=bar"),
    )

    argv = build_argv(spec, tmp_path)

    assert "--network=none" not in argv
    assert "--userns=keep-id" in argv
    assert argv[argv.index("--userns=keep-id") + 1] == "--env"


def test_build_argv_bubblewrap_network_opt_in(tmp_path):
    argv = build_argv(ContainerSpec("bubblewrap", network=True), tmp_path)

    assert "--unshare-net" not in argv


def test_build_argv_bubblewrap_clears_host_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret")
    monkeypatch.setenv("LANG", "C.UTF-8")

    argv = build_argv(ContainerSpec("bubblewrap"), tmp_path, worker="/w/worker.py")

    assert "--clearenv" in argv
    assert "secret" not in argv and "DEEPSEEK_API_KEY" not in argv
    assert argv[argv.index("HOME") + 1] == "/tmp"
    assert argv[argv.index("LANG") + 1] == "C.UTF-8"


def test_build_argv_bubblewrap_mounts_proc_and_dev_and_unshares(tmp_path):
    argv = build_argv(ContainerSpec("bubblewrap"), tmp_path, worker="/w/worker.py")

    assert argv[argv.index("--proc") + 1] == "/proc"
    assert argv[argv.index("--dev") + 1] == "/dev"
    for flag in ("--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try"):
        assert flag in argv


def test_build_argv_bubblewrap_run_args_apply_last(tmp_path):
    spec = ContainerSpec("bubblewrap", run_args=("--setenv", "HOME", "/mine"))

    argv = build_argv(spec, tmp_path, worker="/w/worker.py")

    # After every moka-set flag (so it wins) and before the command.
    assert argv.index("--chdir") < argv.index("/mine") < argv.index("--")


# --- SandboxProcess (integration with the real worker) ---------------------

def test_process_starts_lazily_and_serves_requests(tmp_path):
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path))

    async def scenario():
        try:
            assert proc.running is False
            assert proc.start_count == 0

            out = await proc.request("bash", {"command": "echo hi"})
            assert "hi" in out
            assert proc.running is True
            assert proc.start_count == 1

            await proc.request("write", {"path": "f.txt", "content": "body"})
            read = await proc.request("read", {"path": "f.txt"})
            assert read == "body"
            assert proc.start_count == 1  # reused, not respawned
        finally:
            await proc.stop()

    _run(scenario())
    assert proc.running is False


def test_process_reports_tool_errors(tmp_path):
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path))

    async def scenario():
        try:
            with pytest.raises(SandboxError, match="Unknown tool"):
                await proc.request("nope", {})
            with pytest.raises(SandboxError, match="File not found"):
                await proc.request("read", {"path": "missing.txt"})
        finally:
            await proc.stop()

    _run(scenario())


def test_process_respawns_after_crash(tmp_path):
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path))

    async def scenario():
        try:
            await proc.request("bash", {"command": "echo one"})
            assert proc.start_count == 1

            proc._proc.kill()
            await proc._proc.wait()
            assert proc.running is False

            out = await proc.request("bash", {"command": "echo two"})
            assert "two" in out
            assert proc.start_count == 2
        finally:
            await proc.stop()

    _run(scenario())


def test_process_error_surfaces_stderr(tmp_path):
    proc = SandboxProcess(
        [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
        cwd=str(tmp_path),
    )

    async def scenario():
        try:
            with pytest.raises(SandboxProcessError, match="boom"):
                await proc.request("read", {"path": "x"})
        finally:
            await proc.stop()

    _run(scenario())


def test_process_timeout_stops_the_worker(tmp_path):
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path), timeout=1.0)

    async def scenario():
        try:
            with pytest.raises(SandboxTimeoutError, match="timed out"):
                await proc.request("bash", {"command": "sleep 30"})
            assert proc.running is False
        finally:
            await proc.stop()

    _run(scenario())


def test_a_bash_commands_own_timeout_is_enforced_by_the_worker(tmp_path):
    """The command's limit (the role's ``tool_timeout``) ends it with a normal
    tool result; the worker is not restarted. The request limit only catches a
    worker that hangs, so it is the command's plus slack, not the 1 s default."""
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path), timeout=1.0)

    async def scenario():
        try:
            with pytest.raises(SandboxError, match="timed out after 1s") as raised:
                await proc.request("bash", {"command": "sleep 30", "timeout": 1})
            # The worker's own tool error, not the request limit: nothing restarted.
            assert not isinstance(raised.value, SandboxTimeoutError)
            assert proc.running and proc.start_count == 1
        finally:
            await proc.stop()

    _run(scenario())


def test_the_request_limit_follows_the_commands_timeout_plus_slack(tmp_path):
    from moka_code import sandbox as sandbox_module

    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path), timeout=0.2)

    async def scenario():
        try:
            # A 0.2 s request limit would kill this 0.5 s command; the command's
            # own 5 s timeout (+ slack) lets it finish.
            result = await proc.request("bash", {"command": "sleep 0.5; echo ok", "timeout": 5})
            assert "ok" in result and proc.start_count == 1
        finally:
            await proc.stop()

    assert sandbox_module._BASH_SLACK > 0
    _run(scenario())


def test_no_command_limit_means_no_request_limit_either(tmp_path):
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path), timeout=0.2)

    async def scenario():
        try:
            for no_limit in (0, -1):
                result = await proc.request(
                    "bash", {"command": "sleep 0.5; echo ok", "timeout": no_limit})
                assert "ok" in result
            assert proc.start_count == 1
        finally:
            await proc.stop()

    _run(scenario())


def test_from_spec_none_builds_host_command(tmp_path):
    proc = SandboxProcess.from_spec(ContainerSpec("none"), tmp_path)

    assert proc.command == _worker_command()
    assert proc.cwd == str(tmp_path)


def test_from_spec_container_sets_no_host_cwd(tmp_path):
    proc = SandboxProcess.from_spec(ContainerSpec("podman"), tmp_path)

    assert proc.cwd is None
    assert proc.command[0] == "podman"


# --- SandboxTransport -------------------------------------------------------

def test_transport_executes_over_the_process(tmp_path):
    (tmp_path / "f.txt").write_text("body")
    transport = SandboxTransport.from_spec(ContainerSpec("none"), tmp_path)

    async def scenario():
        try:
            return await transport.execute("read", {"path": "f.txt"})
        finally:
            await transport.stop()

    assert _run(scenario()) == "body"


def test_transport_matches_in_process_on_tool_errors(tmp_path):
    inproc = InProcessTransport(MinimalToolset(tmp_path))
    sandbox = SandboxTransport.from_spec(ContainerSpec("none"), tmp_path)

    async def scenario():
        try:
            return (
                await inproc.execute("read", {"path": "missing.txt"}),
                await sandbox.execute("read", {"path": "missing.txt"}),
            )
        finally:
            await sandbox.stop()

    inproc_result, sandbox_result = _run(scenario())
    assert inproc_result == sandbox_result


def test_transport_streams_bash_output(tmp_path):
    transport = SandboxTransport.from_spec(ContainerSpec("none"), tmp_path)
    chunks = []

    async def scenario():
        try:
            return await transport.execute(
                "bash",
                {"command": "echo streamed"},
                on_output=lambda stream, data: chunks.append((stream, data)),
            )
        finally:
            await transport.stop()

    result = _run(scenario())

    assert any("streamed" in data for _, data in chunks)
    assert chunks[0][0] == "stdout"
    assert "streamed" in result


def test_transport_cancel_kills_the_command_not_the_worker(tmp_path):
    """2026-12-02: a stop kills the turn's command only; a background one, and
    the worker it runs in, go on. Cancelling a background request's task kills it."""
    transport = SandboxTransport.from_spec(ContainerSpec("none"), tmp_path, timeout=30.0)

    async def scenario():
        try:
            background = asyncio.create_task(transport.execute(
                "bash", {"command": "sleep 30", "background": True}))
            seen = []
            task = asyncio.create_task(transport.execute(
                "bash", {"command": "echo partial; sleep 30"},
                on_output=lambda stream, data: seen.append(data)))
            await wait_until(lambda: len(transport.process._pending) == 2 and seen)
            started = transport.process.start_count
            assert transport.cancel_active("bash") is True
            result = await asyncio.wait_for(task, timeout=5)
            assert "partial" in result and "[exit:-9]" in result
            assert not background.done() and transport.process.running
            assert transport.process.start_count == started
            assert transport.cancel_active("read") is False

            background.cancel()
            await asyncio.gather(background, return_exceptions=True)
            assert transport.process._pending == {}
            assert await transport.execute("bash", {"command": "echo still"}) == "[stdout]\nstill\n[exit:0]"
        finally:
            await transport.stop()

    _run(scenario())


# --- preflight / build ------------------------------------------------------

def test_build_command_podman(tmp_path):
    (tmp_path / "Containerfile.moka").write_text("FROM x\n")
    spec = ContainerSpec("podman", "img", dockerfile="Containerfile.moka")

    command = build_command(spec, tmp_path)

    assert command == [
        "podman", "build", "-t", "img",
        "-f", str(tmp_path / "Containerfile.moka"), str(tmp_path),
    ]


def test_build_command_labels_the_image_with_its_sandbox(tmp_path):
    (tmp_path / "gpu.Containerfile").write_text("FROM x\n")
    spec = ContainerSpec("podman", "moka-gpu", dockerfile="gpu.Containerfile", name="gpu")

    command = build_command(spec, tmp_path)

    assert command[:6] == ["podman", "build", "-t", "moka-gpu", "--label", "moka.sandbox=gpu"]


def _inspected(monkeypatch, answers):
    """``subprocess.run`` answering ``image inspect`` and ``images`` from ``answers``."""
    import moka_code.sandbox as sandbox

    seen = []

    class _Done:
        def __init__(self, stdout, code=0):
            self.stdout, self.returncode, self.stderr = stdout, code, ""

    def run(argv, **kwargs):
        seen.append(argv)
        for key, answer in answers.items():
            if key in argv:
                return _Done(answer)
        return _Done("", 1)

    monkeypatch.setattr(sandbox.subprocess, "run", run)
    return seen


def test_image_info_reads_size_and_build_time(monkeypatch):
    from moka_code.sandbox import image_info

    _inspected(monkeypatch, {"inspect": json.dumps([{
        "Id": "abc", "Size": 2863609079, "Created": "2026-12-14T19:29:15.123456789Z"}])})

    info = image_info(ContainerSpec("podman", "moka-gpu"))

    assert info == {"id": "abc", "size": 2863609079,
                    "created": datetime(2026, 12, 14, 19, 29, 15, 123456, tzinfo=timezone.utc).timestamp()}
    assert image_info(ContainerSpec("bubblewrap")) is None


def test_image_info_none_when_the_image_is_missing(monkeypatch):
    from moka_code.sandbox import image_info

    _inspected(monkeypatch, {})
    assert image_info(ContainerSpec("podman", "moka-gpu")) is None


def test_build_stale_compares_the_build_file_with_the_image(tmp_path):
    import os

    from moka_code.sandbox import build_stale

    file = tmp_path / "gpu.Containerfile"
    file.write_text("FROM x\n")
    os.utime(file, (1000, 1000))
    spec = ContainerSpec("podman", "moka-gpu", dockerfile=str(file))

    assert build_stale(spec, created=999) is True
    assert build_stale(spec, created=1001) is False
    assert build_stale(ContainerSpec("podman", "moka-gpu"), created=1) is None


def test_old_images_are_the_untagged_ones_labelled_with_the_sandbox(monkeypatch):
    from moka_code.sandbox import old_images

    seen = _inspected(monkeypatch, {
        "images": "sha256:old1\nsha256:old1\n",
        "inspect": json.dumps([{"Id": "sha256:old1", "Size": 10, "Created": "2026-12-14T19:29:15Z",
                                "Labels": {"moka.sandbox": "gpu"}}]),
    })

    found = old_images("podman", "gpu")

    assert found == [{"id": "sha256:old1", "sandbox": "gpu", "size": 10,
                      "created": datetime(2026, 12, 14, 19, 29, 15, tzinfo=timezone.utc).timestamp()}]
    listed = seen[0]
    assert "dangling=true" in listed and "label=moka.sandbox=gpu" in listed
    assert seen[1] == ["podman", "image", "inspect", "sha256:old1"]


def test_build_command_none_without_dockerfile_or_image(tmp_path):
    assert build_command(ContainerSpec("podman", "img"), tmp_path) is None
    assert build_command(ContainerSpec("podman", dockerfile="Containerfile"), tmp_path) is None
    assert build_command(ContainerSpec("none"), tmp_path) is None


def test_containerfile_starter_builds_on_python_with_other_bases_commented():
    text = containerfile_starter("dev")
    active = [line for line in text.splitlines() if line and not line.startswith("#")]

    # python:3.12-slim ships python3 (the worker's interpreter): no install.
    assert active == ["FROM python:3.12-slim", "WORKDIR /workspace"]
    assert "# FROM debian:stable-slim" in text and "# FROM ubuntu" in text
    assert "install -y --no-install-recommends python3" in text   # for those bases
    assert "/sandbox build dev" in text and "/sandbox edit dev image" in text


def test_containerfile_name_is_conventional():
    assert containerfile_name("podman") == "Containerfile"
    assert containerfile_name("docker") == "Dockerfile"


def test_runtime_available_none_true():
    assert runtime_available(ContainerSpec("none")) is True


def test_runtime_available_uses_which(monkeypatch):
    import moka_code.sandbox as sandbox

    monkeypatch.setattr(
        sandbox.shutil, "which", lambda b: "/usr/bin/podman" if b == "podman" else None
    )

    assert runtime_available(ContainerSpec("podman")) is True
    assert runtime_available(ContainerSpec("docker")) is False
    assert runtime_available(ContainerSpec("bubblewrap")) is False


def test_image_present(monkeypatch):
    import moka_code.sandbox as sandbox

    class _Result:
        returncode = 0

    monkeypatch.setattr(sandbox.subprocess, "run", lambda *a, **k: _Result())

    assert image_present(ContainerSpec("podman", "img")) is True
    assert image_present(ContainerSpec("none")) is True
    assert image_present(ContainerSpec("podman")) is True


def test_run_build_streams_and_returns_code(tmp_path):
    lines = []

    code = _run(run_build(
        [sys.executable, "-c", "print('building')"],
        cwd=tmp_path,
        on_output=lines.append,
    ))

    assert code == 0
    assert any("building" in line for line in lines)


# --- selection / wiring -----------------------------------------------------

def test_build_transport_spec_none_is_none():
    from moka_code.harness.harness import _build_transport

    assert _build_transport(None, ".") is None
    assert _build_transport(ContainerSpec("none"), ".") is None


def test_build_transport_spec_container(tmp_path):
    from moka_code.harness.harness import _build_transport

    transport = _build_transport(ContainerSpec("bubblewrap"), str(tmp_path))

    assert isinstance(transport, SandboxTransport)


# --- image build time --------------------------------------------------------

def _inspect(monkeypatch, stdout, returncode=0):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, returncode, stdout, ""))


def test_image_created_reads_an_rfc3339_time_with_nanoseconds(monkeypatch):
    from moka_code.sandbox import image_created

    _inspect(monkeypatch, '[{"Created": "2026-10-05T12:00:00.123456789Z"}]')

    spec = ContainerSpec("podman", "img", dockerfile="/x/Containerfile")
    assert image_created(spec) == 1791201600.123456


def test_image_created_is_none_when_unknown(monkeypatch):
    from moka_code.sandbox import image_created

    spec = ContainerSpec("podman", "img", dockerfile="/x/Containerfile")
    _inspect(monkeypatch, "", returncode=1)                       # not built
    assert image_created(spec) is None
    _inspect(monkeypatch, "not json")
    assert image_created(spec) is None
    _inspect(monkeypatch, '[{"Created": "2026-10-05T12:00:00Z"}]')
    assert image_created(ContainerSpec("podman", "img")) is None  # nothing to build
    assert image_created(ContainerSpec("bubblewrap")) is None


def test_a_reply_far_over_64_kib_arrives(tmp_path):
    """A read's whole reply is one JSONL line (an image in base64): asyncio's
    64 KiB default line limit stalled the reader for ever."""
    (tmp_path / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(1_000_000))
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path), timeout=10)

    async def scenario():
        try:
            reply = await proc.request("read", {"path": "shot.png", "max_image_bytes": 5 << 20})
            assert len(reply["image"]["data"]) > 1_000_000
        finally:
            await proc.stop()

    _run(scenario())


def test_a_reply_over_the_pipe_limit_fails_fast(tmp_path, monkeypatch):
    """Past the limit the request fails at once, and stopping the worker (its
    unread output left in a paused pipe) does not hang."""
    import time

    import moka_code.sandbox as sandbox

    monkeypatch.setattr(sandbox, "_PIPE_LIMIT", 1 << 16)
    (tmp_path / "big.txt").write_text("x" * 500_000)
    proc = SandboxProcess(_worker_command(), cwd=str(tmp_path), timeout=30)

    async def scenario():
        start = time.monotonic()
        with pytest.raises(SandboxProcessError, match="reply over"):
            await proc.request("read", {"path": "big.txt"})
        assert time.monotonic() - start < 10
        assert proc.running is False

    _run(scenario())


def test_base_args_replace_mokas_own_flags_bubblewrap(tmp_path, monkeypatch):
    monkeypatch.setenv("MOKA_TEST_VAR", "seen")
    spec = ContainerSpec("bubblewrap", base_args=("--ro-bind", "/usr", "/usr", "--setenv", "X", "$MOKA_TEST_VAR", "--setenv", "Y", "$MOKA_UNSET_VAR"))
    argv = build_argv(spec, tmp_path, worker="/w/worker.py", interpreter="/usr/bin/python3")
    # Its own, in place of moka's: no --clearenv, no /etc; "$NAME" the host's variable.
    assert "--clearenv" not in argv and "/etc" not in argv
    assert argv[1:4] == ["--ro-bind", "/usr", "/usr"]
    assert argv[argv.index("X") + 1] == "seen"
    assert argv[argv.index("Y") + 1] == ""
    # What moka needs, still there: the network switch, the worker, the workspace.
    assert "--unshare-net" in argv
    assert argv[argv.index("--dir") + 1] == "/opt"
    assert "/opt/moka_worker.py" in argv and "/workspace" in argv
    assert argv[-2:] == ["/usr/bin/python3", "/opt/moka_worker.py"]


def test_base_args_replace_mokas_own_flags_container(tmp_path):
    spec = ContainerSpec("podman", image="img", base_args=("--memory", "4g"), run_args=("--pids-limit", "9"))
    argv = build_argv(spec, tmp_path, worker="/w/worker.py")
    assert argv[:4] == ["podman", "run", "-i", "--rm"]
    assert argv[4:6] == ["--memory", "4g"]
    assert "--read-only" not in argv and "--cap-drop=all" not in argv
    assert "--network=none" in argv
    assert argv.index("--pids-limit") > argv.index("--memory")
    assert argv[-3:] == ["img", "python3", "/opt/moka_worker.py"]


def test_default_base_args_are_what_moka_runs_without_them(tmp_path):
    with_defaults = build_argv(ContainerSpec("podman", image="img", base_args=tuple(default_base_args("podman"))), tmp_path, worker="/w")
    assert with_defaults == build_argv(ContainerSpec("podman", image="img"), tmp_path, worker="/w")
