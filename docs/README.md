# moka user guide

Start with the guide for what you are trying to do. The README is the short
overview; these pages go into more detail.

| Guide | Use it when |
|---|---|
| [Getting started](getting-started.md) | You are installing moka and want a first working setup |
| [Models and providers](models.md) | You need to connect llama.cpp, OpenRouter, DeepSeek, or another server |
| [Permissions and roles](permissions.md) | You want to control what the model can read, write, and run |
| [MCP servers](mcp.md) | You want the model to use tools from an MCP server |
| [Configuration](configuration.md) | You need to find, edit, or reload a setting |
| [Sandboxes](sandboxes.md) | You want tools to run inside podman, docker, or bubblewrap |
| [Scripts and headless runs](headless.md) | You want to run moka from a script or another program: `moka list`, `moka prompt`, `moka serve` |
| [Troubleshooting](troubleshooting.md) | Something does not connect, list models, or start |

For the complete command list, run `/help` inside moka. For contributor setup,
see [CONTRIBUTING.md](../CONTRIBUTING.md).
