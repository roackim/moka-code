"""Reusable prompts: ``!name arg1 arg2`` in the input expands a markdown file.

One prompt per file, ``<name>.md``: global in ``<config>/prompts/`` and local in
the workspace's ``.moka/prompts/`` (a local one wins over a global one of the
same name). The whole file is the template; ``{moka:name}`` is a parameter
(namespaced, so braces in code or JSON are just text). The parameters are the
distinct names in order of first appearance, an argument is a bare word or a
quoted phrase, and the last parameter takes the rest of the line. The call is
the first line: what follows is the user's own text, sent after the prompt. The menu
description is the first non-empty line; a ``#`` one is only that, never sent. Files are read when used: nothing is
cached or watched.

Skills are ``!name`` too: every ``SKILL.md`` under the workspace's
``.agents/skills/`` (any depth), named by its frontmatter ``name`` (else its
folder) and described by its ``description``. A prompt of the same name wins.
A skill has no parameters: its call's arguments are the user's text. What is
sent is a line naming the skill's file, then the file without its frontmatter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from moka_code import settings

PROMPTS_DIRNAME = "prompts"
LOCAL_DIRNAME = ".moka"
SCOPES = ("global", "local")
SKILL = "skill"                                 # a skill's scope
SKILLS_DIR = Path(".agents") / "skills"
SKILL_FILE = "SKILL.md"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
#: ``!name`` at the very start of the input (a leading space sends it literally).
_CALL_RE = re.compile(r"!([A-Za-z0-9][A-Za-z0-9_-]*)(?=\s|$)")
#: ``{moka:param}``; anything else, braces included, is literal text.
_PARAM_RE = re.compile(r"\{moka:([A-Za-z_][A-Za-z0-9_]*)\}")
_HIDDEN_PREFIXES = ("_", ".")

_STARTER = """\
# Short description (shown in the ! menu)

Review {moka:file}, focusing on {moka:focus}.
"""

#: The bundled global prompts, kept in sync by ``seed_global_prompts``.
SEEDED = {"moka-config": """\
# Configure moka: sandboxes, prompts, roles, servers, settings

Help me configure moka, the terminal chat app you are running in. If I wrote
what I need below, start there. Otherwise, before reading or changing anything,
ask me what I want to configure (a sandbox, an MCP server, a prompt, a role, a
server, a setting or a theme) and what I want it to do.

## Where the configuration lives

- The config folder is almost always `~/.config/moka`: look there first. Only
  when `$MOKA_CONFIG_DIR` is set is it that folder instead.
- `ui.toml`, `context.toml`, `debug.toml`: settings, one commented line per key
  showing its default. Uncomment and change a line; never invent keys.
- `servers.toml`: one `[servers.<name>]` table per server, with a commented
  example per provider. `api_key = "$NAME"` reads the environment variable NAME;
  anything else is the key itself. Prefer `"$NAME"` to pasting a key.
- `mcp.toml`: one `[servers.<name>]` table per MCP server. `type = "stdio"`
  launches a local `command`/`args` (with optional `env`); `type = "http"`
  reaches a `url` (with optional `headers`). `$NAME` reads the environment.
- `roles/<name>.toml`: a role (description, prompt, color, technical settings),
  commented in place. `[tools]` sets the built-in tools no/ask/yes; `[mcps]`
  sets each MCP server's tools no/ask/yes (unset = no).
- `themes/<name>.toml`: a color palette, explained in its header.
- `state.toml` and `projects/*/project.toml` are written by moka: never edit them.

These files explain themselves: read the file and follow its comments. When a
settings, servers or MCP file is missing, ask me to run `/config <section>` (ui,
context, debug, servers, mcp): it writes the commented template.

## Sandboxes

- One file per sandbox. Global: `<config>/sandboxes/<name>.toml`. This project
  only: `<config>/projects/<dir>_<hash>/sandboxes/<name>.toml`, in the folder
  whose `project.toml` has `path` = this workspace. Names are unique across both.
  `/sandbox path <name>` prints a sandbox's file.
- That project folder exists only once this project has a local sandbox (or
  started one); no folder means no local sandbox. Never create it yourself (moka
  computes the hash): ask me to run `/sandbox create <name> <type> local`.
- `type` is `podman`, `docker` or `bubblewrap`:
  - `bubblewrap`: the host's own binaries, read-only, and the workspace; no
    image, no build. Enough when the host already has the tools.
  - `podman` / `docker`: a container from `image`; `dockerfile` (relative to the
    sandbox file) is what `image` is built from.
- Other keys: `description` (picker), `network` (default false), `run_args`
  (runtime flags appended last; bind sources must already exist on the host),
  `base_args` (in place of moka's own flags, what the tools see and how they
  are kept in; moka still adds the worker, the workspace and the network
  switch; `"$NAME"` is the host's variable),
  `instructions` (told to the model while the sandbox is active). No other key.
- For a new sandbox, ask me to run `/sandbox create <name> <type> [global|local]`:
  it writes a commented starter for that type, which you then edit. For a
  container it also writes the starter `<name>.Containerfile` (`.Dockerfile` for
  docker) next to it, already named by `dockerfile`; `/sandbox path <name> image`
  prints where it is, and you can edit it too.
- moka never builds an image by itself: after a change, I run
  `/sandbox build <name>`, then `/sandbox start <name>` (`/sandbox restart` when
  it is already active).
- Inside a sandbox the config folder is out of reach: if you cannot read it, say
  so and ask me to run `/sandbox stop`.

## MCP servers

- `mcp.toml` in the config folder: one `[servers.<name>]` table per MCP server.
  The name is yours and is also the prefix of its tools (`<server>__<tool>`).
- A local server, launched as a subprocess:

  ```toml
  [servers.filesystem]
  type    = "stdio"
  command = "npx"
  args    = ["-y", "@modelcontextprotocol/server-filesystem", "/home/me"]
  # env   = { API_TOKEN = "$MCP_TOKEN" }
  # tool_timeout = 60
  ```

- A remote server, reached over Streamable HTTP:

  ```toml
  [servers.remote]
  type = "http"
  url  = "https://mcp.example.com/mcp"
  # headers = { Authorization = "Bearer $TOKEN" }
  ```

- `type` is `stdio` or `http`; a table named after one may omit it. The allowed
  keys are exactly: stdio `type`, `command`, `args`, `env`, `tool_timeout`; http
  `type`, `url`, `headers`, `tool_timeout`. Never invent a key. `$NAME` (or
  `${NAME}`) reads the environment; prefer it to pasting secrets. `tool_timeout`
  is seconds for one tool call (default 60).
- A server's tools stay hidden until a role enables it. In `roles/<name>.toml`,
  the `[mcps]` table has one line per server, using `no` / `ask` / `yes` (unset
  = no); that one value covers every tool of the server. Edit the role with
  `/role edit`, or change the file.
- `mcp.toml` is structured and never rewritten by moka. If it is missing, ask me
  to run `/config mcp` and then edit the template it writes.
- After an edit I run `/reload`. `/mcp` lists servers, their state and tool
  count; `/mcp <server>` lists that server's tools. A server that fails to start
  shows as unavailable there with the reason.

## Prompts

- One prompt per file, `<name>.md` (letters, digits, `_` and `-`). Global:
  `<config>/prompts/`; this project only: `.moka/prompts/` in the workspace
  (wins over a global one of the same name).
- A first line starting with `#` is the description shown in the `!` menu; it is
  not sent.
- `{moka:<name>}` is a parameter, filled from the call's arguments in order of
  first appearance: a bare word or a "quoted phrase", the last parameter taking
  the rest of the line. Any other brace is plain text.
- The call `!name args` is the first line of a message; the lines after it are
  sent after the prompt, so write the prompt to stand on its own.
- Prompts are read when used: no reload needed.

## How to work

- Read a file before changing it; change only what I asked; keep its comments.
- Ask before overwriting or deleting a file.
- Show what you changed.
- moka's slash commands are mine to run, not yours: end with the one that
  applies the change (`/reload` for settings, servers, mcp, roles and themes;
  the `/sandbox` ones above).
"""}


class PromptError(Exception):
    """The invocation cannot be expanded; the message says why."""


@dataclass(frozen=True)
class Expansion:
    """A ``!name args`` call expanded: ``prompt`` is the filled template, ``rest``
    the user's own text from the second line on (sent after the prompt)."""
    call: str
    prompt: str
    rest: str = ""

    @property
    def name(self) -> str:
        return _CALL_RE.match(self.call).group(1)

    @property
    def text(self) -> str:
        """What is sent."""
        return f"{self.prompt}\n\n{self.rest}" if self.rest else self.prompt

    @property
    def typed(self) -> str:
        """What the user typed (``[e]`` edit puts it back)."""
        return f"{self.call}\n\n{self.rest}" if self.rest else self.call

    @property
    def meta(self) -> Dict[str, Any]:
        """The history entry's ``prompt`` field: ``text`` is ``prompt`` then ``rest``."""
        return {"call": self.call, "chars": len(self.prompt)}


def from_history(content: str, meta: Any) -> Optional[Expansion]:
    """The expansion a history entry was sent from (its ``prompt`` field), if any."""
    if not (isinstance(meta, dict) and isinstance(meta.get("call"), str)
            and isinstance(meta.get("chars"), int) and _CALL_RE.match(meta["call"])):
        return None
    chars = meta["chars"]
    return Expansion(meta["call"], content[:chars], content[chars:].strip())


@dataclass(frozen=True)
class Prompt:
    name: str
    scope: str                      # "global", "local" or "skill"
    path: Path
    #: A skill's file relative to the workspace (named in what is sent).
    shown_path: str = ""

    @property
    def text(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def body(self) -> str:
        """The template sent: the text without its ``#`` description line; a
        skill's without its frontmatter, after a line naming its file."""
        if self.scope == SKILL:
            return (f"Use the skill {self.name} ({self.shown_path}; paths in it are "
                    f"relative to its folder):\n\n{split_frontmatter(self.text)[1]}")
        return body_of(self.text)

    @property
    def params(self) -> List[str]:
        return [] if self.scope == SKILL else params_of(self.body)

    @property
    def description(self) -> str:
        if self.scope == SKILL:
            return split_frontmatter(self.text)[0].get("description", "")
        for line in self.text.splitlines():
            line = line.strip().lstrip("#").strip()
            if line:
                return line
        return ""


# --- locations ----------------------------------------------------------------

def scope_dir(scope: str, workspace: str | Path) -> Path:
    if scope == "global":
        return settings.get_config_dir() / PROMPTS_DIRNAME
    if scope == "local":
        return Path(workspace) / LOCAL_DIRNAME / PROMPTS_DIRNAME
    raise ValueError(f"Scope must be one of {', '.join(SCOPES)}")


def validate_name(name: str) -> str:
    name = name.strip()
    if not _NAME_RE.match(name):
        raise ValueError(
            "Prompt name may only contain letters, digits, '_' and '-' "
            "and must start with a letter or digit")
    return name


# --- reading --------------------------------------------------------------------

def split_frontmatter(text: str) -> tuple[Dict[str, str], str]:
    """A ``---`` frontmatter's top-level ``key: value`` fields (a folded or
    indented value joined into one line) and the text after it."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text
    fields: Dict[str, str] = {}
    key = None
    for line in lines[1:end]:
        field = re.match(r"([A-Za-z_][\w-]*):\s*(.*)$", line)
        if field and not line[:1].isspace():
            key, value = field.group(1), field.group(2).strip()
            fields[key] = "" if value in (">", "|", ">-", "|-") else value.strip("'\"")
        elif key and line.strip():
            fields[key] = f"{fields[key]} {line.strip()}".strip()
    return fields, "\n".join(lines[end + 1:]).strip()


def list_skills(workspace: str | Path) -> Dict[str, Prompt]:
    """Every ``SKILL.md`` under the workspace's ``.agents/skills/``, by name."""
    root = Path(workspace)
    found: Dict[str, Prompt] = {}
    for path in sorted((root / SKILLS_DIR).rglob(SKILL_FILE)):
        try:
            name = split_frontmatter(path.read_text(encoding="utf-8"))[0].get("name")
        except (OSError, UnicodeDecodeError):
            continue
        name = name or path.parent.name
        if name.startswith(_HIDDEN_PREFIXES) or not _NAME_RE.match(name):
            continue
        found.setdefault(name, Prompt(name, SKILL, path, str(path.relative_to(root))))
    return found


def list_prompts(workspace: str | Path) -> Dict[str, Prompt]:
    """Every prompt and skill by name, sorted; a local file replaces a global
    one, and either replaces a skill."""
    found: Dict[str, Prompt] = list_skills(workspace)
    for scope in SCOPES:
        directory = scope_dir(scope, workspace)
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            if path.stem.startswith(_HIDDEN_PREFIXES) or not _NAME_RE.match(path.stem):
                continue
            found[path.stem] = Prompt(path.stem, scope, path)
    return dict(sorted(found.items()))


def body_of(text: str) -> str:
    """``text`` without a ``#`` description line (its first non-empty line)."""
    lines = text.splitlines()
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is None or not lines[first].lstrip().startswith("#"):
        return text
    return "\n".join(lines[first + 1:])


def params_of(template: str) -> List[str]:
    """The distinct parameter names of ``template``, in order of first appearance."""
    names: List[str] = []
    for match in _PARAM_RE.finditer(template):
        if match.group(1) not in names:
            names.append(match.group(1))
    return names


def render(template: str, values: Dict[str, str]) -> str:
    return _PARAM_RE.sub(lambda match: values[match.group(1)], template)


# --- invoking -------------------------------------------------------------------

def _take(rest: str) -> tuple[str, str]:
    """The next argument of ``rest`` (bare word or quoted phrase) and what follows."""
    rest = rest.lstrip()
    if rest[:1] in ("'", '"'):
        end = rest.find(rest[0], 1)
        if end != -1:
            return rest[1:end], rest[end + 1:]
    word = re.match(r"\S+", rest)
    return word.group(0), rest[word.end():]


def split_args(rest: str, count: int) -> List[str]:
    """``rest`` as at most ``count`` arguments; the last one is the remainder."""
    values: List[str] = []
    while len(values) < count - 1 and rest.strip():
        value, rest = _take(rest)
        values.append(value)
    rest = rest.strip()
    if count and len(values) == count - 1 and rest:
        quoted = rest[0] in ("'", '"') and rest.endswith(rest[0]) and len(rest) > 1
        values.append(rest[1:-1] if quoted and rest.count(rest[0]) == 2 else rest)
    elif not count and rest:
        values.append(rest)             # reported as an error by the caller
    return values


def expand(text: str, workspace: str | Path,
           clean_args: Callable[[str], str] = lambda arguments: arguments) -> Optional[Expansion]:
    """``text``'s ``!name args`` call expanded, or ``None`` when ``text`` is not a
    call (it is sent as typed). The arguments end with the first line; the lines
    after it are the user's own text. Raises ``PromptError`` for an unknown
    prompt or the wrong arguments. ``clean_args`` prepares the arguments (the UI
    turns ``@path`` mentions into plain paths)."""
    line, _, rest = text.partition("\n")
    call = _CALL_RE.match(line)
    if call is None:
        return None
    name = call.group(1)
    prompts = list_prompts(workspace)
    if name not in prompts:
        available = ", ".join(f"!{n}" for n in prompts) or "none (see /prompt)"
        raise PromptError(f"Unknown prompt: !{name}. Available: {available}")
    if prompts[name].scope == SKILL:
        # No parameters: the call's arguments start the user's text.
        own = "\n".join(part for part in (clean_args(line[call.end():]).strip(),
                                          clean_args(rest).strip()) if part)
        return Expansion(f"!{name}", prompts[name].body.strip(), own)
    template = prompts[name].body
    names = params_of(template)
    values = split_args(clean_args(line[call.end():]), len(names))
    if not names and values:
        raise PromptError(f"!{name} takes no arguments")
    if len(values) < len(names):
        missing = " ".join(f"<{n}>" for n in names[len(values):])
        raise PromptError(f"!{name} needs {' '.join(f'<{n}>' for n in names)}; missing {missing}")
    prompt = render(template, dict(zip(names, values))).strip()
    return Expansion(line.rstrip(), prompt, clean_args(rest).strip())


# --- creating -------------------------------------------------------------------

def seed_global_prompts() -> list[Path]:
    """Keep each bundled ``SEEDED`` prompt in sync with its code text.

    A missing file is written; a file whose content differs from the bundled
    text (an older seed) is rewritten, so ``!moka-config`` never goes stale
    after an upgrade. Local prompts and user-created prompt names are never
    touched. Returns the paths written or updated.
    """
    directory = settings.get_config_dir() / PROMPTS_DIRNAME
    changed = []
    for name, text in SEEDED.items():
        path = directory / f"{name}.md"
        if path.exists():
            try:
                current = path.read_text(encoding="utf-8")
            except OSError:
                current = None
            if current == text:
                continue
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        changed.append(path)
    return changed


def ensure_prompt_file(name: str, scope: str, workspace: str | Path) -> Path:
    """The prompt's file in ``scope``, created from a starter when missing."""
    path = scope_dir(scope, workspace) / f"{validate_name(name)}.md"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_STARTER, encoding="utf-8")
    return path
