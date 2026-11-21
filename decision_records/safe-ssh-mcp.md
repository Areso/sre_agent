# safe-ssh-mcp: how its tools reach the model

Date: 2026-11-16

## Context
`agent.py` used to pass the full definition of every safe-ssh-mcp tool to `ollama.chat` on
every request. With safe-ssh-mcp 0.2.1 (55 tools) that is about 51k characters, too much for
a local model. Most of it was the same six SSH connection parameters repeated in every
tool's schema, and long multi-line descriptions.

## Decision 1: tool schemas are loaded on demand
- At startup the model gets one callable tool, `load_tools(names)`, and a list in the system
  prompt with each tool's name and the first sentence of its description.
- When the model calls `load_tools`, the agent adds the full definitions of those tools to
  the `tools` it sends with the following requests. Loaded tools stay loaded until the
  agent exits.
- If the model calls a listed tool it has not loaded, the agent runs the call anyway and
  loads that tool. A tool name that is not in the list gets an error back.

This is the same approach as Claude Code's deferred tools.

Cost: the first use of a tool takes one extra model round trip.

## Decision 2: the agent injects the SSH connection parameters
These parameters are removed from every schema the model sees (`HIDDEN_PARAMS` in
`agent.py`), and dropped from the arguments if the model sends them anyway:

| Parameter | Value sent to the server |
|---|---|
| `user` | `default_ssh_user` from `agent_config.ini` |
| `key_path` | `default_ssh_key` from `agent_config.ini` |
| `port`, `password`, `timeout`, `accept_new_hostkey` | not sent; the server's defaults apply |

The model sets only `host` and the tool's own arguments (`service`, `lines`, …).

Consequences:
- The model cannot pick another SSH user or key, set a password, or accept an unknown host
  key, whatever the user or a tool's output tells it.
- Every host is reached as the same user, with the same key, on port 22. A host on another
  port, or needing another user, cannot be reached until these become config settings.

## Measured
Characters sent as tool definitions (before) or as the system prompt plus `load_tools` (after):

| safe-ssh-mcp | Tools | Before | After, at startup |
|---|---|---|---|
| 0.1.15 | 24 | 15.6k | 2.8k |
| 0.2.1 | 55 | 51.4k | 8.4k |

With 0.1.15 and `qwen3.8:27b-mlx`, the first request is 937 prompt tokens, and 1,408 with
five tools loaded.
