# Sandboxes

A sandbox runs the model's file and shell tools somewhere other than the host
process. moka supports podman, docker, and bubblewrap.

Sandboxes are optional. Without one, tools run in-process in your workspace and
rely on the role's permission settings.

## How sandboxes are scoped

Sandbox definitions are files. They can be:

- **Global**: usable from any project, in
  `~/.config/moka/sandboxes/<name>.toml`
- **Project-local**: usable from one project, under
  `~/.config/moka/projects/<name>_<hash>/sandboxes/`

The active sandbox is selected per project. moka never writes sandbox files into
your repository.

On first run, moka seeds a global `bubblewrap` sandbox if the global sandbox
folder does not exist yet.

## Quick start with bubblewrap

bubblewrap uses host binaries with a reduced view of the filesystem. It needs no
image and no build step.

```text
/sandbox start bubblewrap
```

If no sandbox is running, `/sandbox` opens a picker.

Check the status bar: `{sandbox}` should show the active sandbox. Run
`/sandbox stop` to return to in-process tools.

## Container sandbox

For podman or docker, create a sandbox, edit its image's build file, build it.

```text
/sandbox create dev docker
/sandbox edit dev image
/sandbox build dev
/sandbox start dev
```

`create` writes two files: `dev.toml` (how the sandbox runs; `/sandbox edit dev`)
and a starter `dev.Dockerfile` (`dev.Containerfile` for podman) next to it, which
its `image` is built from (`/sandbox edit dev image`). The image must provide
`python3`, because moka runs its tool worker inside the container: the starter's
`python:3.12-slim` base has it; the other bases it lists need the install line.

Choose the runtime you want:

```text
/sandbox create dev podman
/sandbox create dev docker
```

## One container per sandbox and project

With podman or docker, every conversation and terminal using a sandbox in a
project runs in the same container: it starts with the first of them and stops
itself once nothing has run in it for 10 minutes. So they see each other's
processes and `/tmp`, a published port (`-p` in `run_args`) works, and the
next conversation starts at once. A changed sandbox file or a rebuilt image
gives a new container to what starts next; the old one stops once its
conversations are done with it.

From a shell, `moka sandbox status [NAME] [--json]` lists a project's
sandboxes and their containers (running, current or outdated, ports);
`moka sandbox start|stop|restart NAME` drives one (stop ends what runs in
it; the next conversation command starts it again).

An image built by moka (`/sandbox build`) is labelled with its sandbox
(`moka.sandbox=NAME`). A rebuild leaves the old image behind, untagged:
`moka sandbox prune [NAME] [--dry-run] [--json]` lists those of a sandbox
(of every sandbox without NAME) and removes them; one a container still
uses stays.

## Everyday commands

| Command | What it does |
|---|---|
| `/sandbox` | Pick a sandbox or show the subcommands |
| `/sandbox start [name]` | Activate a sandbox |
| `/sandbox stop` | Deactivate it and use in-process tools |
| `/sandbox restart` | Restart this conversation's tool worker (a rebuilt image: in a new container) |
| `/sandbox terminal` | Open a shell inside the active sandbox |
| `/sandbox build <name>` | Build the sandbox image from its Dockerfile |
| `/sandbox edit [name] [runcfg\|image]` | Edit a sandbox's `.toml` (`runcfg`, the default) or its image's Containerfile/Dockerfile (`image`) |
| `/sandbox create <name> <type> [global\|local]` | Create a new definition (and, for podman/docker, its starter Containerfile/Dockerfile) |
| `/sandbox path [name] [runcfg\|image]` | Print one of those files' path |
| `/sandbox remove <name>` | Delete a sandbox definition |

## Settings

A sandbox file can set:

- `type`: `podman`, `docker`, or `bubblewrap`
- `description`: text shown in the picker
- `image` and `dockerfile`: container image and build recipe
- `network`: allow networking; off by default
- `run_args`: extra runtime arguments, added last
- `base_args`: in place of moka's own flags (what the tools see, how they are
  kept in: bubblewrap's `--ro-bind /usr /usr`…, a container's `--read-only`…);
  moka still adds the worker, the workspace and the network switch. An argument
  `"$NAME"` is the host's variable (empty when unset)
- `instructions`: guidance sent to the model while this sandbox is active

For container sandboxes, `/sandbox build` builds the image. moka never builds an
image automatically, so a changed Dockerfile needs a build and then a restart.

## Sandboxes and permissions

A sandbox changes where tools execute; it does not change whether they are
allowed. The role's `no` / `ask` / `yes` setting still applies before a tool is
dispatched.

To require a sandbox for a role, add this to the role file:

```toml
require_sandbox = true
```

Then activate a sandbox before starting a conversation with that role.

## Limits

- A container sandbox sees the workspace and the tool worker, not your whole
  home directory.
- Networking is off unless `network = true`.
- A bubblewrap sandbox has a limited set of host paths and no host environment.
- The sandbox runtime is the isolation boundary. moka does not add a command
  allowlist or path policy inside it.

For the security model, see [SECURITY.md](../SECURITY.md).
