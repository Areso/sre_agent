# SRE agent

Interactive agent: a local Ollama model diagnoses Linux servers over SSH using the
[safe-ssh-mcp](https://github.com/Areso/safe-ssh-mcp) read-only tools.

## Requirements
- [uv](https://docs.astral.sh/uv/) (also provides `uvx`, used to launch the MCP server)
- Ollama running locally, with a model that supports tool calling
- SSH key access to the target hosts; each host must already be in `~/.ssh/known_hosts`

## Run
```bash
uv sync
uv run agent.py
```

If the SSH key has a passphrase, enter it before starting, so it doesn't end up in the
shell history (zsh syntax; in bash use `read -rsp "Passphrase: " SSH_KEY_PASSPHRASE`):
```zsh
read -rs "SSH_KEY_PASSPHRASE?Passphrase: "; export SSH_KEY_PASSPHRASE
uv run agent.py
```

Then ask, e.g. `check whether example.com is okay: CPU, load, disk, failed units`.
Quit with `exit`, Ctrl+C or Ctrl+D.

On startup the agent checks that Ollama is reachable and that the configured model
exists and supports tool calling (and thinking, if enabled), and exits with a clear
message otherwise.

## Example session
The model picks the tools itself. It first sees only their names and one-line summaries,
and loads the full definitions of the ones it needs. The agent fills in the SSH user and
key from the config; the model can't set them
(see [decision_records/safe-ssh-mcp.md](decision_records/safe-ssh-mcp.md)).

```text
$ uv run agent.py
🚀 Launching via STDIO: uvx safe-ssh-mcp@0.2.3 --transport stdio

SRE Agent Ready! (Using Key: id_rsa)
Type 'exit', or press Ctrl+C / Ctrl+D to quit.

You: check CPU consumption and load average on server.example.com
   (Thinking...)
====Loading Tools: get_ps_aux_top_cpu_consumers, get_top, get_uptime
   (Thinking...)
====Calling Tool: get_ps_aux_top_cpu_consumers
      Host: server.example.com | User: root | Key: ...ssh/id_rsa
====Calling Tool: get_top
      Host: server.example.com | User: root | Key: ...ssh/id_rsa
====Calling Tool: get_uptime
      Host: server.example.com | User: root | Key: ...ssh/id_rsa
   (Thinking...)
```

The answer is printed as Markdown; rendered, it looks like this:

> **Agent:** Here's the status of **server.example.com**:
>
> **🚨 CPU consumption: critical**
>
> The CPU is **93.8% utilized** (almost no idle time). The main culprit:
>
> | PID | User | %CPU | %MEM | Command |
> |---|---|---|---|---|
> | **48211** | app | **96.9%** | 2.3% | `python3 /opt/app/worker.py` |
> | 1204 | mysql | 0.5% | 24.1% | `/usr/sbin/mysqld` |
> | 1317 | rabbitmq | 0.3% | 6.2% | RabbitMQ (Erlang) |
> | 1375 | app | 0.2% | 1.8% | `python3 /opt/api/server.py` |
>
> ⚠️ **`worker.py` (PID 48211)** has been running for 12 days and has accumulated
> **17,961 minutes** of CPU time. It's pinned to one core at ~97% and is very likely
> the cause of the high load.
>
> **Load average**
>
> `2.66, 2.73, 2.48` (1m, 5m, 15m): steady around 2.5–2.7, which is high for a
> small box and matches the runaway `worker.py`.
>
> **Memory**
> - Total ~1.9 GB, used 1.37 GB, free ~94 MB
> - No swap configured
> - `mysqld` uses ~24% of RAM (473 MB)
>
> **🎯 Recommendation**
> 1. Investigate what `worker.py` is doing (an infinite loop or a stuck task).
> 2. Restart it if that's safe.
>
> Would you like me to look deeper into that process or check its logs?

With `qwen3.8:27b-mlx` on an M1 Max (64 GB), a session like this one takes about
3 minutes from question to answer: ~95 s reading input and ~50–70 s writing output,
over three model calls. Tool definitions are loaded only when needed and `get_top` is
cut to 30 lines, so the last call reads only ~6.3k tokens; the dense model is just slow
at both reading and writing.  
The **mixture-of-experts** `qwen3.6:35b-a3b` answers the same question in about
35 seconds, ~12 s of it loading the model. It skips `get_top` (it calls
`get_ps_aux_top_cpu_consumers` and `get_uptime`) and still finds the runaway process.

## Configuration
Everything lives in `agent_config.ini`. Every key is required, except that only the
selected transport needs its own setting (`mcp_stdio_command` or `mcp_server_url`).
- `mcp_transport`: `stdio` (launch the server) or `sse` (connect to a running one)
- `mcp_stdio_command`: how to launch the MCP server (pinned PyPI version, or a local checkout for development)
- `mcp_server_url`: server URL, used with `sse`
- `ollama_model`, `ollama_think`: model and whether it reasons before answering
- `ollama_temperature`, `ollama_seed`: sampling; `0` and a fixed seed make runs as repeatable as Ollama allows
- `default_ssh_user`, `default_ssh_key`: used for every host; the model can't change them
- `log_prompts`, `log_responses`, `log_tools`: write requests and responses to `prompts/`

If the SSH key has a passphrase, set `SSH_KEY_PASSPHRASE` before starting (see [Run](#run)).

## TODO
- Migrate to `mcp` 2.x (`Tool.inputSchema` → `Tool.input_schema`).

## License
MIT, see [LICENSE](LICENSE).
