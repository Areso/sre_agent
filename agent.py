import asyncio
import configparser
import json
import ollama
import os
import shlex
import sys
from datetime import datetime
from contextlib import asynccontextmanager

from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client, StdioServerParameters
from mcp.client.session import ClientSession

REQUIRED_KEYS = [
    "mcp_transport", "ollama_model", "ollama_think", "ollama_temperature", "ollama_seed",
    "default_ssh_user", "default_ssh_key",
    "log_prompts", "log_responses", "log_tools",
]

def load_config(path="agent_config.ini"):
    """Load settings from the ini file. It is the only source of truth: missing keys are an error."""
    config = configparser.ConfigParser()
    if not config.read(path):
        raise SystemExit(f"Config file not found: {path}")
    if "agent" not in config:
        raise SystemExit(f"Missing [agent] section in {path}")
    agent = config["agent"]

    missing = [k for k in REQUIRED_KEYS if k not in agent]
    transport = agent.get("mcp_transport", "").lower()
    if transport == "sse" and "mcp_server_url" not in agent:
        missing.append("mcp_server_url")
    elif transport == "stdio" and "mcp_stdio_command" not in agent:
        missing.append("mcp_stdio_command")
    elif transport and transport not in ("sse", "stdio"):
        raise SystemExit(f"mcp_transport must be 'sse' or 'stdio', got {transport!r}")
    if missing:
        raise SystemExit(f"Missing keys in {path}: {', '.join(missing)}")

    try:
        return {
            "mcp_transport":     transport,
            "mcp_server_url":    agent.get("mcp_server_url"),
            "mcp_stdio_command": agent.get("mcp_stdio_command"),
            "ollama_model":      agent["ollama_model"],
            "ollama_think":      agent.getboolean("ollama_think"),
            "ollama_temperature": agent.getfloat("ollama_temperature"),
            "ollama_seed":       agent.getint("ollama_seed"),
            "default_ssh_user":  agent["default_ssh_user"],
            "default_ssh_key":   os.path.expanduser(agent["default_ssh_key"]),
            "log_prompts":       agent.getboolean("log_prompts"),
            "log_responses":     agent.getboolean("log_responses"),
            "log_tools":         agent.getboolean("log_tools"),
        }
    except ValueError as e:
        raise SystemExit(f"Invalid value in {path}: {e}")

_cfg = load_config()
MCP_TRANSPORT    = _cfg["mcp_transport"]
MCP_SERVER_URL   = _cfg["mcp_server_url"]
MCP_STDIO_COMMAND= _cfg["mcp_stdio_command"]
OLLAMA_MODEL     = _cfg["ollama_model"]
OLLAMA_THINK     = _cfg["ollama_think"]
OLLAMA_OPTIONS   = {"temperature": _cfg["ollama_temperature"], "seed": _cfg["ollama_seed"]}
DEFAULT_SSH_USER = _cfg["default_ssh_user"]
DEFAULT_SSH_KEY  = _cfg["default_ssh_key"]
LOG_PROMPTS      = _cfg["log_prompts"]
LOG_RESPONSES    = _cfg["log_responses"]
LOG_TOOLS        = _cfg["log_tools"]

def _json_default(obj):
    """json.dump fallback: Ollama's pydantic objects (e.g. assistant messages) become dicts, anything else a string."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(exclude_none=True)
    return str(obj)

def _log_prompt(action: str, prompt) -> None:
    """Write the outgoing messages list to prompts/prompt_<timestamp>.json."""
    if not LOG_PROMPTS:
        return
    try:
        os.makedirs("prompts", exist_ok=True)
        iso_time = datetime.now().isoformat().replace(":", "-").replace(".", "-")
        with open(os.path.join("prompts", f"prompt_{iso_time}.json"), "w") as f:
            json.dump({"action": action, "prompt": prompt}, f, indent=4, default=_json_default)
    except Exception:
        pass

def _log_response(action: str, response) -> None:
    """Write the raw Ollama response to prompts/response_<timestamp>.json."""
    if not LOG_RESPONSES:
        return
    try:
        os.makedirs("prompts", exist_ok=True)
        iso_time = datetime.now().isoformat().replace(":", "-").replace(".", "-")
        if isinstance(response, dict):
            safe = response
        elif hasattr(response, "model_dump"):
            safe = response.model_dump()
        else:
            safe = str(response)
        with open(os.path.join("prompts", f"response_{iso_time}.json"), "w") as f:
            json.dump({"action": action, "response": safe}, f, indent=4, default=_json_default)
    except Exception as e:
        print(f"Failed to log response: {e}")

def _log_tools(tools) -> None:
    """Write the tool definitions to prompts/tools_<timestamp>.json."""
    if not LOG_TOOLS:
        return
    try:
        os.makedirs("prompts", exist_ok=True)
        iso_time = datetime.now().isoformat().replace(":", "-").replace(".", "-")
        if isinstance(tools, (list, dict)):
            safe = tools
        elif hasattr(tools, "model_dump"):
            safe = tools.model_dump()
        else:
            safe = str(tools)
        with open(os.path.join("prompts", f"tools_{iso_time}.json"), "w") as f:
            json.dump({"tools": safe}, f, indent=4, default=_json_default)
    except Exception as e:
        print(f"Failed to log tools: {e}")

@asynccontextmanager
async def get_mcp_streams():
    """Context manager to yield MCP streams based on the chosen transport."""
    if MCP_TRANSPORT == "sse":
        print(f"🔌 Connecting via SSE to {MCP_SERVER_URL}...")
        async with sse_client(MCP_SERVER_URL) as streams:
            yield streams
    elif MCP_TRANSPORT == "stdio":
        print(f"🚀 Launching via STDIO: {MCP_STDIO_COMMAND}")
        # shlex safely splits the command string into a list for subprocess
        cmd_parts = [os.path.expanduser(p) for p in shlex.split(MCP_STDIO_COMMAND)]
        server_params = StdioServerParameters(
            command=cmd_parts[0],
            args=cmd_parts[1:],
            env=os.environ.copy() # Inherit environment variables
        )
        async with stdio_client(server_params) as streams:
            yield streams
    else:
        raise ValueError(f"Unknown mcp_transport in config: {MCP_TRANSPORT}")

async def ainput(prompt: str) -> str:
    """input() that waits on the event loop instead of blocking it, so Ctrl+C can cancel it."""
    print(prompt, end="", flush=True)
    loop = asyncio.get_running_loop()
    line_ready = loop.create_future()

    def on_stdin_readable():
        # Called by the event loop when the user has pressed Enter (or Ctrl+D).
        # The future may already be finished if Ctrl+C cancelled it; don't set it twice.
        if line_ready.done():
            return
        line_ready.set_result(sys.stdin.readline())

    stdin_fd = sys.stdin.fileno()
    loop.add_reader(stdin_fd, on_stdin_readable)
    try:
        line = await line_ready
    finally:
        loop.remove_reader(stdin_fd)
    if not line:  # Ctrl+D
        raise EOFError
    return line.rstrip("\n")

async def check_model(client: ollama.AsyncClient) -> None:
    """Exit with a clear message if the configured model is missing or can't do what the agent needs."""
    try:
        info = await client.show(OLLAMA_MODEL)
    except ConnectionError as e:
        raise SystemExit(str(e))
    except ollama.ResponseError as e:
        if e.status_code == 404:
            raise SystemExit(
                f"Model '{OLLAMA_MODEL}' is not available in Ollama. "
                f"Pull it with 'ollama pull {OLLAMA_MODEL}' or change ollama_model in agent_config.ini."
            )
        raise SystemExit(f"Ollama failed to describe model '{OLLAMA_MODEL}': {e.error}")

    capabilities = info.capabilities
    if capabilities is None:
        # Very old Ollama servers don't report capabilities; let the first request decide.
        print(f"Warning: Ollama didn't report capabilities for '{OLLAMA_MODEL}'; skipping the tool support check.")
        return
    if "tools" not in capabilities:
        raise SystemExit(
            f"Model '{OLLAMA_MODEL}' doesn't support tool calling (capabilities: {', '.join(capabilities)}). "
            "Change ollama_model in agent_config.ini."
        )
    if OLLAMA_THINK and "thinking" not in capabilities:
        raise SystemExit(
            f"Model '{OLLAMA_MODEL}' doesn't support thinking, but ollama_think = true. "
            "Set ollama_think = false in agent_config.ini."
        )

# SSH connection parameters that every safe-ssh-mcp tool takes. They are removed from the
# schemas the model sees: user and key_path are filled in from the config, the rest keep the
# server's defaults. See decision_records/safe-ssh-mcp.md.
HIDDEN_PARAMS = ("user", "port", "password", "key_path", "timeout", "accept_new_hostkey")

LOAD_TOOLS_NAME = "load_tools"
LOAD_TOOLS = {
    'type': 'function',
    'function': {
        'name': LOAD_TOOLS_NAME,
        'description': "Makes tools from the list in the system prompt callable. Call it before using them.",
        'parameters': {
            'type': 'object',
            'properties': {
                'names': {'type': 'array', 'items': {'type': 'string'}, 'description': "Tool names to load"},
            },
            'required': ['names'],
        },
    },
}

def to_ollama_tool(tool) -> dict:
    """Ollama definition of an MCP tool, without the connection parameters the agent fills in."""
    schema = dict(tool.inputSchema)
    schema['properties'] = {k: v for k, v in schema.get('properties', {}).items() if k not in HIDDEN_PARAMS}
    schema['required'] = [k for k in schema.get('required', []) if k not in HIDDEN_PARAMS]
    return {
        'type': 'function',
        'function': {'name': tool.name, 'description': tool.description, 'parameters': schema},
    }

def summarize(description) -> str:
    """First sentence of a tool description, for the tool list in the system prompt."""
    text = " ".join((description or "").split())
    end = text.find(". ")
    return text if end == -1 else text[:end + 1]

def build_system_prompt(summaries: dict) -> str:
    tool_list = "\n".join(f"- {name}: {summary}" for name, summary in summaries.items())
    return (
        "You are a helpful Site Reliability Engineer (SRE) Agent. "
        "You diagnose Linux servers over SSH with the read-only tools listed below. "
        "The SSH user and key are filled in automatically; never ask for them. "
        "If the user does not specify a host, ask for it.\n\n"
        f"Only {LOAD_TOOLS_NAME} is callable at first. Before using other tools, call {LOAD_TOOLS_NAME} "
        "with the names of all the tools you need. They become callable on your next turn "
        "and stay loaded for the rest of the session.\n\n"
        f"Tools:\n{tool_list}"
    )

def load_tools(names, catalog: dict, ollama_tools: list) -> tuple[str, list]:
    """Add the named tools' definitions to ollama_tools. Returns the answer for the model and the names added."""
    if isinstance(names, str):  # some models send "a, b" instead of a list
        names = [n.strip() for n in names.split(",")]
    names = [n for n in (names or []) if isinstance(n, str) and n]
    unknown = [n for n in names if n not in catalog]
    added = []
    for name in names:
        if name in catalog and catalog[name] not in ollama_tools:
            ollama_tools.append(catalog[name])
            added.append(name)
    loaded = [n for n in names if n in catalog]
    parts = []
    if loaded:
        parts.append(f"Loaded: {', '.join(loaded)}. Call them now.")
    if unknown:
        parts.append(f"Unknown tools: {', '.join(unknown)}. Use names from the list.")
    return " ".join(parts) or "Error: pass the tool names to load in `names`.", added

async def run_agent():
    # Check the model before launching the MCP server, so a bad config fails fast
    ollama_client = ollama.AsyncClient()
    await check_model(ollama_client)

    async with get_mcp_streams() as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            # 1. Fetch tools. Only their names and summaries go into the system prompt;
            #    the model loads the schemas it needs with load_tools.
            mcp_tools = await session.list_tools()
            catalog = {tool.name: to_ollama_tool(tool) for tool in mcp_tools.tools}
            summaries = {tool.name: summarize(tool.description) for tool in mcp_tools.tools}
            ollama_tools = [LOAD_TOOLS]
            _log_tools(ollama_tools)
            messages = []
            system_prompt = build_system_prompt(summaries)
            messages.append({'role': 'system', 'content': system_prompt})

            print("\nSRE Agent Ready! (Using Key: " + os.path.basename(DEFAULT_SSH_KEY) + ")")
            print("Type 'exit', or press Ctrl+C / Ctrl+D to quit.")

            while True:
                try:
                    user_input = await ainput("\nYou: ")
                except EOFError:
                    print()
                    break
                if user_input.lower() in ["quit", "exit"]:
                    break
                messages.append({'role': 'user', 'content': user_input})

                while True:
                    print("   (Thinking...)")
                    _log_prompt("chat", messages)
                    response = await ollama_client.chat(
                        model=OLLAMA_MODEL,
                        messages=messages,
                        tools=ollama_tools,
                        think=OLLAMA_THINK,
                        options=OLLAMA_OPTIONS,
                    )
                    _log_response("chat", response)
                    messages.append(response['message'])

                    if not response['message'].get('tool_calls'):
                        print(f"\nAgent: {response['message'].get('content', '')}")
                        break

                    # B. Handle Tool Calls
                    for tool in response['message']['tool_calls']:
                        func_name = tool['function']['name']
                        args = dict(tool['function']['arguments'] or {})

                        if func_name == LOAD_TOOLS_NAME:
                            tool_output, added = load_tools(args.get('names'), catalog, ollama_tools)
                            print(f"====Loading Tools: {', '.join(added) or 'none'}")
                            if added:
                                _log_tools(ollama_tools)
                            messages.append({'role': 'tool', 'content': tool_output, 'tool_name': func_name})
                            continue
                        if func_name not in catalog:
                            tool_output = f"Error: unknown tool {func_name!r}. Use only tools from the list."
                            messages.append({'role': 'tool', 'content': tool_output, 'tool_name': func_name})
                            continue
                        if catalog[func_name] not in ollama_tools:
                            # Called without load_tools: run it anyway, and send its schema from now on
                            ollama_tools.append(catalog[func_name])
                            _log_tools(ollama_tools)

                        # The model never sets the SSH connection parameters; see HIDDEN_PARAMS
                        for param in HIDDEN_PARAMS:
                            args.pop(param, None)
                        args['user'] = DEFAULT_SSH_USER
                        args['key_path'] = DEFAULT_SSH_KEY
                        if args.get('host') in ['localhost', 'self', 'local']:
                            args['host'] = '127.0.0.1'

                        print(f"====Calling Tool: {func_name}")
                        print(f"      Host: {args.get('host')} | User: {args.get('user')} | Key: ...{args.get('key_path')[-10:]}")

                        try:
                            result = await session.call_tool(func_name, arguments=args)
                            tool_output = result.content[0].text
                        except Exception as e:
                            tool_output = f"Error: {str(e)}"

                        tool_output = f"[{func_name} host={args.get('host')}] {tool_output}"
                        messages.append({'role': 'tool', 'content': tool_output, 'tool_name': func_name})

if __name__ == "__main__":
    try:
        asyncio.run(run_agent())
    except KeyboardInterrupt:
        # asyncio.run cancels run_agent on Ctrl+C, which closes the MCP session and server first
        print("\nBye.")