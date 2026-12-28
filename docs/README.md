<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/aixplain-logo-light.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/aixplain-logo-dark.svg">
    <img src="assets/aixplain-logo-dark.svg" alt="aixplain" width="420">
  </picture>
</p>

<h1 align="center">aixplain SDK</h1>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-2ea44f?style=flat-square" alt="License"></a>
  <a href="https://studio.aixplain.com/browse"><img src="https://img.shields.io/badge/Marketplace-900%2B%20models%20%26%20tools-0b74de?style=flat-square" alt="Marketplace size"></a>
  <a href="https://discord.gg/aixplain"><img src="https://img.shields.io/badge/Discord-Join-5865F2?style=flat-square&logo=discord&logoColor=white" alt="Discord"></a>
</p>

**Build, deploy, and run autonomous AI agents — governed by default, in a few lines of Python.**

aixplain is the operating system for autonomous AI: multi-agent orchestration with **runtime governance on every action**, across cloud, on-prem, edge, and local. The full lifecycle — build → evaluate → deploy → monitor → evolve — on one runtime, instead of stitching tools together.

**On your terms** — **your data** in your perimeter, **your cost** free on local models and tools, pay as you go in the cloud, **your independence** across any model or infrastructure, no lock-in.

Build any agent — knowledge (RAG), data, custom-logic, integration, and team — via **SDK, API, CLI, or MCP**, on a marketplace of **900+ models, tools, and integrations**.

## Why aixplain

Less to build, less to operate:

- **Deploy with one call** — `agent.save()` promotes an agent to a persistent, versioned endpoint; no Dockerfiles, queues, or autoscaling to manage.
- **No integration glue** — reach [900+ models, tools, and integrations](#marketplace) through one key; skip per-provider SDKs, auth, and rate-limit handling.
- **Guardrails you don't have to build** — allow-lists, per-asset permissions, rate and usage limits, and access control enforced at runtime.
- **Self-debugging** — step-level traces of every plan, tool call, and outcome.
- **Run it anywhere** — the same definition runs in the cloud, on-prem, at the edge, or locally.
- **Works with your coding agent** — native [MCP support](#marketplace) for MCP-compatible IDEs and coding agents.

## How it works

The portable runtime behind aixplain agents: orchestration, governed asset serving, and observability across cloud, on-prem, edge, and local. See the [documentation](https://docs.aixplain.com) for the full architecture.

<p align="center">
  <img src="assets/aixplain-agentic-os-architecture.svg" alt="aixplain Agentic OS architecture — governed execution loop (Planner, Orchestrator, Inspector, Bodyguard) over the infrastructure services, deployable on cloud, on-prem, edge, and local" width="100%">
</p>

---

## Quick start

> **SDK v1 was removed in 0.3.0.** The legacy factory API (`aixplain.factories`, `aixplain.modules`, `aixplain.enums`, ...) no longer ships; v2 is the only supported surface. Those imports now fail with an error naming the v2 replacement. The last release that contained v1 is **0.2.48** and stays installable — see the [migration guide](../MIGRATION.md).

```bash
pip install aixplain
```

Get your API key from your aixplain account, then expose it to the SDK:

```bash
export AIXPLAIN_API_KEY=<your-key>
```

### Create and run your first agent

```python
from aixplain import Aixplain

aix = Aixplain()  # reads AIXPLAIN_API_KEY from the environment

search_tool = aix.Tool.get("tavily/tavily-web-search/tavily")
search_tool.allowed_actions = ["search"]

agent = aix.Agent(
    name="Research agent",
    description="Answers questions with concise web-grounded findings.",
    instructions="Use the search tool when needed and cite key findings.",
    tools=[search_tool],
)
agent.save()

result = agent.run(
    query="Who is the CEO of OpenAI? Answer in one sentence.",
)
print(result.data.output)
```

> Runs return typed objects — read outputs with `result.data.output`, not dict indexing.

### Enable built-in toolkits

Agents can use the worker's built-in toolkits — a sandboxed filesystem (`file`),
a Python interpreter (`python`) and a shell (`bash`) — without onboarding any
asset. They are a capability toggle on the agent, not entries in `tools`:

```python
from aixplain.v2 import Aixplain

aix = Aixplain()  # reads AIXPLAIN_API_KEY from the environment

agent = aix.Agent(
    name="Workspace agent",
    instructions="Read the uploaded files and compute the summary statistics.",
    builtin_tools=["file", "python"],
)
agent.save()

fetched = aix.Agent.get(agent.id)
fetched.builtin_tools.append("bash")
fetched.save()
```

`aixplain.v2.BuiltinToolkit` (`FILE` / `PYTHON` / `BASH`) is available for
autocompletion, but the field takes plain strings and the SDK never validates
them — a toolkit the worker does not know, or one turned off for the deployment,
is dropped at run time with an `AgentWarning` on the run result (`result.warnings`)
rather than rejected here.

#### Bash needs a team grant

Bash runs shell commands, so it needs a grant for the agent's team. aiXplain
support enables it for a team. Without the grant, a save that adds `bash` fails
with HTTP 403:

```python
from aixplain.v2 import ResourceError

try:
    fetched.save()
except ResourceError as error:
    print(error.status_code)  # 403
    print(error)
# Failed to save agent 'Workspace agent': Your team cannot create agents with bash.
# Ask aiXplain support to enable bash for your team. To save the agent without bash,
# remove 'bash' from builtin_tools. (err.agent_bash_team_not_granted)
```

`agent.duplicate()` of an agent with bash fails in the same way. The grant
belongs to the team that owns the agent, not to the user who runs it:

| Case | Result |
|---|---|
| The team has the grant | The save works. Runs can use `run_command`. |
| The team has no grant, and the save adds bash | The save fails with HTTP 403. |
| The team has no grant, and the agent already had bash | The save works. Runs skip bash and say so in `result.warnings`. |
| The agent moves to another team | Runs use the grant of the new team. |

There is no `include`. Python sees the workspace exactly when both `file` and
`python` are enabled; the worker infers that rather than exposing a knob.

#### Give shell commands more time

A shell command stops after 60 seconds by default. To change the limit, put a
`BashToolkit` in the list in place of `"bash"`. `timeout` is in seconds and
`max_output_bytes` limits the output of one command:

```python
from aixplain.v2 import Aixplain, BashToolkit

aix = Aixplain()

agent = aix.Agent(
    name="Build agent",
    instructions="Build the project and run its test suite.",
    builtin_tools=["file", BashToolkit(timeout=900, max_output_bytes=200_000)],
)
agent.save()

result = agent.run("Run the full test suite and report the failures.")
for warning in result.warnings:
    print(warning.message)
# On a worker that allows 600 seconds at most, this prints:
# Built-in toolkit 'bash' timeout value 900 exceeds AIXPLAIN_BASH_TIMEOUT_CAP_SECONDS (600s),
# the longest one call may run on this worker. Each call now stops after 600s.
```

The dict `{"toolkit": "bash", "timeout": 900}` works too. The SDK checks only
that each value is a whole number greater than 0. The worker has its own upper
limits, and an operator can change them. A value above a limit is lowered to it,
and `result.warnings` tells you, as the example shows. Only `bash` takes options.

> Requires the built-in toolkit rollout on the backend. Until it ships, the
> field is accepted by the SDK but has no effect on a run.

### Make an agent faster

These settings are saved with the agent, so every later `agent.run(...)` uses them:

```python
from aixplain.v2 import Aixplain, EffortPolicy, EffortRouter

aix = Aixplain()

agent = aix.Agent(
    name="Research assistant",
    description="Answers questions with a search tool.",
    instructions="Search before you answer a factual question.",
    tools=[search],
    llm={"id": "<llm id>", "parameters": {"temperature": 0.3, "repetition_penalty": 1.15}},
    max_tokens=4096,
    effort_policy=EffortPolicy(
        router=EffortRouter(backend="judge", threshold=0.15),  # is a tool needed at all?
        direct_effort="none",
        tool_select_effort="medium",
        after_tool_effort="low",
        max_tool_calls_per_turn=2,
        tool_select_note="Write one specific query.",
    ),
    tool_result_max_chars=20_000,
    tool_result_trim={"search": {"keep_fields": ["title", "url", "text"], "max_items": 5}},
    tool_overrides={"search": {"name": "web_search"}},
    thinking_deadline_seconds=8,  # then answer without more thinking
)
agent.save()

agent.run("Who won the last final?")

# For one run:
agent.run("Hi", execution_params={"effort_policy": {"after_tool_effort": "none"}})
agent.run("Compare both reports.", execution_params={"effort_policy": False})
```

A plain dict works in place of each class, in snake_case or camelCase. Set a field
to `None` and save to clear it. A run uses the settings saved on the platform, not the
ones the local object holds, so save before you run. A run's `effort_policy` is merged over the saved one
field by field, and the settings keyed by tool are merged by tool.
A model call dropped at `thinking_deadline_seconds` or
`after_tool_thinking_deadline_seconds` is made again without thinking; the provider
still bills the dropped call, which is not in the run's usage. A team's
sub-agents use the settings saved on each of them.

### Build a multi-agent team

```python
from aixplain import Aixplain, Inspector

aix = Aixplain()  # reads AIXPLAIN_API_KEY from the environment
search_tool = aix.Tool.get("tavily/tavily-web-search/tavily")
search_tool.allowed_actions = ["search"]

def never_edit(text: str) -> bool:
    return False

def passthrough(text: str) -> str:
    return text

# Config is plain data — strings for action/targets/severity, and a Metric,
# asset-id string, or function for the `metric` (the universal judge).
# Function judges run in an isolated sandbox: use module-level functions that
# rely only on their own arguments and imports (no closures, lambdas sharing a
# statement, or REPL-defined functions; those raise ValueError). The SDK binds
# them as `evaluator_fn` / `edit_fn`, the names the engine runs.
noop_inspector = Inspector(
    name="noop-output-inspector",
    severity="low",
    targets=["output"],
    action="edit",
    metric=never_edit,
    editor=passthrough,
)

researcher = aix.Agent(
    name="Researcher",
    instructions="Find and summarize reliable sources.",
    tools=[search_tool],
)

team_agent = aix.Agent(
    name="Research team",
    instructions="Research the topic and return exactly 5 concise bullet points.",
    subagents=[researcher],
    inspectors=[noop_inspector],
)
team_agent.save(save_subcomponents=True)

response = team_agent.run(
    query="Compare OpenAI and Anthropic in exactly 5 concise bullet points.",
)
print(response.data.output)
```

Execution order:

```text
Human prompt: "Compare OpenAI and Anthropic in exactly 5 concise bullet points."

Team agent
├── Planner: breaks the goal into research and synthesis steps
├── Orchestrator: routes work to the right subagent
├── Researcher subagent
│   └── Tavily search tool: finds and summarizes reliable sources
├── Inspector: validates the output against a runtime policy
└── Orchestrator: composes and returns the final answer
```

> **SDK v1 (legacy):** removed in 0.3.0; last shipped in 0.2.48 — see the [migration guide](../MIGRATION.md) and the [SDK v1 docs](https://docs.aixplain.com/1.0/).

---

## Marketplace

The [aixplain Marketplace](https://studio.aixplain.com/browse) is a catalog of **900+ models, tools, and integrations**. Every asset is reachable through the same three outlets — **SDK, API, and MCP** — with a single API key 🔑.

For MCP-compatible clients and IDEs, assets (for example Opus 4.6, Kimi, Qwen, Airtable, Slack) are served through aixplain-hosted MCP endpoints. See the [MCP servers docs](https://docs.aixplain.com/api-reference/mcp-servers).

```json
{
  "ms1": {
    "url": "https://models-mcp.aixplain.com/mcp/<AIXPLAIN_ASSET_ID>",
    "headers": {
      "Authorization": "Bearer <AIXPLAIN_APIKEY>",
      "Accept": "application/json, text/event-stream"
    }
  }
}
```

---

## Data handling and deployment

- **Your data stays yours** — never used to train foundation models; agent memory is opt-in. SOC 2 Type II; TLS 1.2+ in transit, encrypted at rest.
- **Governed at runtime** — Inspector and Bodyguard enforce allow-lists, per-asset permissions, rate and usage limits, and access control on every execution.
- **Deploy anywhere** — cloud, on-prem, edge, or local; air-gapped and VPC available on-prem or local.
- **Run metadata is sent with agent runs** — `userAgent`, plus `region`, `language`, `ipAddress`, `latitude`, `longitude` and `timezone` from a one-time `ipinfo.io` lookup. See [run-metadata.md](./run-metadata.md).

Learn more at aixplain [Security](https://aixplain.com/security/) and aixplain [pricing](https://aixplain.com/pricing/).

---

## Run metadata

Agent runs send a `metaData` object alongside your query. It carries `userAgent`
and — derived from a one-time `https://ipinfo.io/json` lookup made from the machine
running the SDK — `region`, `language`, `ipAddress`, `latitude`, `longitude`, and
`timezone`. The platform uses `region`/`language`/`timezone` for locale-aware agent
execution.

- The lookup runs **once per process**, on your first agent run, with a 2-second timeout.
- If it fails or is blocked, the run proceeds normally with those fields `null`.
- Set `AIXPLAIN_NO_TELEMETRY=1` (or `AIXPLAIN_DISABLE_GEOLOCATION=1`) to skip the lookup entirely; those fields are then sent as `null`.
- It applies to direct agent runs. Runs routed through a session (`agent.run(query, session=...)`) and model runs do not send it.

Full field-by-field disclosure: [run-metadata.md](./run-metadata.md).

---

## Pricing

Start free, then scale with usage-based pricing.

- **Pay as you go** — prepaid usage with no surprise overage bills.
- **Subscription plans** — reduce effective consumption-based rates.
- **Custom enterprise pricing** — available for advanced scale and deployment needs.

Learn more at aixplain [pricing](https://aixplain.com/pricing/).

---

## Community & support

- **Documentation:** [docs.aixplain.com](https://docs.aixplain.com)
- **Example agents**: [https://github.com/aixplain/cookbook](https://github.com/aixplain/cookbook)
- **Learn how to build agents**: [https://academy.aixplain.com/student-registration/](https://academy.aixplain.com/student-registration/)
- **Meet us in Discord:** [discord.gg/aixplain](https://discord.gg/aixplain)
- **Talk with our team:** [care@aixplain.com](mailto:care@aixplain.com)

---

## License

This project is licensed under the Apache License 2.0. See the [`LICENSE`](LICENSE) file for details.
