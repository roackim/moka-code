# Features — TODO

Agreed in discussion, 2026-12-01. Direction, not state.

| # | Feature | Status | Notes / open questions |
|---|---|---|---|
| 1 | Turn-end notification | **Done** | `ui.turn_end_notify = "" \| "bell" \| "osc9"`; a turn that ends on its own with nothing queued after it. |
| 2 | Background bash | **Done** | No read by id (2026-12-02): the note carries the output when it ends; the role's `tool_timeout` applies. `background: true` on `bash` returns an id at once and buffers the output. Listed in `/shells`, killable with `k`, counted in the status bar. On completion: idle → a turn starts on its own with a short note; mid-turn → the note joins at the next tool boundary, or a turn starts right after this one; a permission/ask form open → wait for the answer; a typed draft is left untouched. Killed on exit; a sandboxed worker must keep them alive. |
| 3 | `@file` | **Done** (already existed) | A fuzzy file picker inserts the path only; the model reads the file. |
| 4 | Fork | **Todo** | Copy the session up to message N. `/fork` opens it in a new tab (needs #5). |
| 5 | Tabs | **Needs design** | Several conversations in one moka, agents working in parallel. Open: concurrent requests sharing llama.cpp's slots; two agents editing the same workspace; how a tab shows busy / waiting for you. |
| 6 | Headless `moka prompt` | **Done** | See [headless.md](headless.md): phase 1 `moka list`, phase 2 `moka prompt`; user guide [docs/headless.md](../docs/headless.md). `moka serve` (one conversation driven over JSON-RPC, for the meta harness): done, see [serve.md](serve.md). |
| 7 | `[write.rules]` / `[edit.rules]` | **Parked** | Path globs, escalate-only like `[bash.rules]`. A guard rail bash can bypass. Add when a real mistake shows the first rule. |

## Dropped

| Feature | Why |
|---|---|
| `/undo` from tool diffs | Misses changes made through bash, so it looks complete when it is not. |
| Shadow-git snapshots / worktree per tab | Git integration discarded. |
| Read-only search tool | An allow list in disguise; models do better with `grep` / `find` through bash. |
