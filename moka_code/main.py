"""Main entry point for moka

A TUI chat app for self-hosted LLM agents. ``moka list`` and ``moka prompt``
run without it (``moka_code.headless``).
"""

import argparse
import os
import sys
import asyncio


def _parser() -> argparse.ArgumentParser:
    from moka_code import __version__

    parser = argparse.ArgumentParser(prog="moka", description="A terminal coding assistant.")
    parser.add_argument("-r", "--resume", action="store_true",
                        help="pick a saved session of this project to resume")
    parser.add_argument("-V", "--version", action="version", version=f"moka {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="{list,prompt,serve,check,project,shell,replay,schema}")

    listing = commands.add_parser(
        "list", help="print what can be chosen (one name per line)",
        description="Print what can be chosen: each line is a value for the "
                    "matching moka prompt flag.")
    listing.add_argument("what", choices=["servers", "models", "efforts", "roles", "sandboxes"])
    listing.add_argument("--server", metavar="NAME", help="models / efforts of this server")
    listing.add_argument("--model", metavar="ID", help="efforts of this model")
    listing.add_argument("--json", action="store_true",
                         help="details as one JSON array; the default is marked")

    prompt = commands.add_parser(
        "prompt", help="run one turn without the TUI and exit",
        description="Run one turn without the TUI: the model's messages on stdout, "
                    "everything else on stderr.")
    prompt.add_argument("task", help="the message to send")
    prompt.add_argument("--print", dest="output", choices=["final", "all", "events"],
                        default="final",
                        help="final: the model's messages (default); all: also thinking "
                             "and tool calls; events: JSONL")
    _add_conversation_flags(prompt)

    serve = commands.add_parser(
        "serve", help="run one conversation driven by JSON-RPC on stdin / stdout",
        description="Run one conversation for another program: JSON-RPC commands on "
                    "stdin, responses and events on stdout, until stdin closes.")
    _add_conversation_flags(serve)

    check = commands.add_parser(
        "check", help="report every config problem and exit",
        description="Prepare the config like every moka command (missing defaults "
                    "created, files synced), then print one line per problem. "
                    "Exit 0: none, 1: some, 2: setup error.")
    check.add_argument("--json", action="store_true",
                       help='one JSON object: {"ok", "notes", "problems": [{"file", "section", "message"}]}')
    project = commands.add_parser(
        "project", help="print this project's folder in moka's config",
        description="Print this project's key and its folder in moka's config "
                    "(projects/<key>/: its own roles and sandboxes); set or clear "
                    "its active sandbox.")
    project.add_argument("--create", action="store_true",
                         help="make the folder (and its project.toml) when missing")
    project.add_argument("--json", action="store_true",
                         help='one JSON object: {"key", "folder", "path", "exists", "sandbox"}')
    active = project.add_mutually_exclusive_group()
    active.add_argument("--sandbox", metavar="NAME",
                        help="make this the project's active sandbox (its tools run there "
                             "unless a command says otherwise)")
    active.add_argument("--no-sandbox", action="store_true",
                        help="clear the project's active sandbox")
    shell = commands.add_parser(
        "shell", help="open a shell in a sandbox, where its tools run",
        description="Replace moka with an interactive shell in a sandbox of this "
                    "project (same mounts, network and limits as its tools; /terminal "
                    "in the TUI), or with one command. Exit 2: no such sandbox, or it "
                    "is not ready.")
    shell.add_argument("--sandbox", metavar="NAME",
                       help="the sandbox (default: the project's active one)")
    shell.add_argument("--keep", action="store_true",
                       help="the default now: podman and docker always run in the container "
                            "the sandbox's chats share (started when none runs; it stops "
                            "itself after 10 minutes unused)")
    shell.add_argument("--no-start", action="store_true",
                       help="podman, docker: exit 3 when the sandbox's container is not "
                            "running, rather than start it")
    shell.add_argument("run", nargs=argparse.REMAINDER, metavar="-- COMMAND",
                       help="run this command instead of a shell, without a TTY; its exit "
                            "code is moka's")
    sandbox = commands.add_parser(
        "sandbox", help="see, start or stop this project's sandbox containers",
        description="podman and docker: a sandbox's conversations and terminals share "
                    "one container per project. status: each sandbox, its containers "
                    "(running, the current one, ports); start: the current one; stop: "
                    "all of the sandbox's, what runs in them ending; restart: both; "
                    "prune: the images its rebuilds left behind, removed (those a "
                    "container uses stay). bubblewrap has none (status lists it, start "
                    "and stop do nothing). Exit 2: no such sandbox, or it is not ready.")
    sandbox.add_argument("action", choices=("status", "start", "stop", "restart", "prune"))
    sandbox.add_argument("name", nargs="?", metavar="NAME",
                         help="the sandbox (status, prune: all of them when left out)")
    sandbox.add_argument("--json", action="store_true",
                         help='status as one JSON object: {"sandboxes": [{"name", "type", '
                              '"current", "containers": [{"name", "running", "current", '
                              '"started", "ports"}]}]}; prune: {"images": [{"id", "sandbox", '
                              '"runtime", "created", "size"}], "removed": [id...]}')
    sandbox.add_argument("--dry-run", action="store_true",
                         help="prune: list the old images, remove nothing")
    replay = commands.add_parser(
        "replay", help="print a conversation file's events (JSONL)",
        description="Print a conversation file (--save's) as the events moka serve "
                    "sends live, one JSON object a line, then a ContextEstimate: a "
                    "past conversation drawn as a live one. Exit 2: not a "
                    "conversation file; 3: no such file.")
    replay.add_argument("file", metavar="FILE")
    schema = commands.add_parser(
        "schema", help="print what the config takes, and its defaults (JSON)",
        description="Print, as one JSON object, what moka's config takes and its "
                    "defaults: server types, built-in tools, a role's defaults, "
                    "context.toml's keys, sandbox types, name pattern and image, "
                    "image types.")
    schema.add_argument("--pretty", action="store_true", help="indented")
    return parser


def _add_conversation_flags(command: argparse.ArgumentParser) -> None:
    """What ``moka prompt`` and ``moka serve`` run with."""
    command.add_argument("--load", metavar="FILE",
                         help="start from this conversation file (never written)")
    command.add_argument("--save", metavar="FILE",
                         help="write the conversation here after each turn (may be --load's path)")
    command.add_argument("--server", metavar="NAME")
    command.add_argument("--model", metavar="ID")
    command.add_argument("--effort", metavar="LEVEL")
    command.add_argument("--role", metavar="NAME")
    where = command.add_mutually_exclusive_group()
    where.add_argument("--sandbox", metavar="NAME")
    where.add_argument("--no-sandbox", action="store_true", help="run tools on the host")


def main():
    """
    Main entry point for moka.
    Wrapps the chatTUI in an async event loop and handles keyboard interrupts gracefully.
    """
    parser = _parser()
    args = parser.parse_args()

    if args.command is not None:
        if args.resume:
            parser.error(f"--resume does not apply to moka {args.command}")
        from moka_code import headless

        if args.command == "list":
            return headless.run_list(args)
        if args.command == "serve":
            return headless.run_serve(args)
        if args.command == "check":
            return headless.run_check(args)
        if args.command == "project":
            return headless.run_project(args)
        if args.command == "shell":
            return headless.run_shell(args)
        if args.command == "sandbox":
            return headless.run_sandbox(args)
        if args.command == "replay":
            return headless.run_replay(args)
        if args.command == "schema":
            return headless.run_schema(args)
        return headless.run_prompt(args)

    # A shell opened by moka's /terminal is marked; moka must not nest in it
    # (two TUIs would fight over one terminal). Refuse before touching it.
    outer = os.environ.get("MOKA_TERMINAL")
    if outer:
        print(f"moka is already running (pid {outer}): this shell was opened by its "
              "/terminal.\nType 'exit' to return to it.", file=sys.stderr)
        return 1

    # Initialize harness first
    print("Initializing moka...")
    from moka_code import settings, startup
    from moka_code.harness.harness import get_harness
    from moka_code.ui.app import chatTUI

    # Load errors stay on the banner (``chatTUI.setup_notes``) until fixed.
    notes = startup.prepare(os.getcwd())
    harness = get_harness()
    print()

    # Apply theme from config
    from moka_code.ui.tui.colors import set_theme
    set_theme(settings.config.get_active_theme())

    tui = chatTUI(harness, resume=args.resume,
                  migration_notice=" · ".join(notes) or None)
    try:
        asyncio.run(tui.run())
    except KeyboardInterrupt:
        # Ctrl+C is normally handled inside the TUI (raw \x03); this is a
        # fallback for an interrupt that arrives before/around the event loop.
        pass
    except BaseExceptionGroup as group:
        # asyncio.TaskGroup wraps failures in an ExceptionGroup whose box-drawing
        # traceback format is noisy. Unwrap to the first real exception so the
        # terminal shows a clean, standard traceback.
        first = group.exceptions[0]
        if not isinstance(first, (KeyboardInterrupt, asyncio.CancelledError)):
            raise first from None
    finally:
        # MCP child processes are host processes; terminate them even when the
        # event loop has already closed.
        from moka_code import mcp

        mcp.close_sync()
    return 0


if __name__ == "__main__":
    sys.exit(main())
