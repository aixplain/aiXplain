---
name: marketplace-search
description: Search the aixplain marketplace for agents, models, tools, and integrations — check whether an asset exists, what it costs, who hosts it, how many of a kind there are — and turn any hit into working code (SDK, REST, MCP config, or an agent that attaches it). Use whenever the user asks what is on aixplain, asks for a model/tool by name or capability, asks the price or host of an aixplain asset, or asks how to call or attach one.
---

# aixplain Marketplace Search

Searches the aixplain catalog through the `aixplain-marketplace-search` MCP server, then hands back
something runnable. One `search` covers all four asset types at once — you never need to know whether
the thing you want is a model, a tool, an agent, or an integration.

Every fact you report must come from a tool result. Never invent an asset, price, host, or count.
If every type returns `total: 0`, say the asset is not on the marketplace.

## Setup check

The tools are named `mcp__aixplain-marketplace-search__*`. If they are missing, or the server connects but
its tools fail to load, the API key is almost always missing or wrong. Check whether it is set, without
printing it:

```bash
printenv AIXPLAIN_API_KEY >/dev/null && echo "key is set" || echo "key is missing"
```

If it is missing, tell the user where to put it, then to restart Claude Code. Keys come from
https://app.aixplain.com/team/settings?tab=api-keys.

- **Claude desktop app:** add it to `~/.claude/settings.json`, keeping what is already there. The app may not
  read keys exported in a terminal profile. This stores the key in plain text, so say so.

  ```json
  {"env": {"AIXPLAIN_API_KEY": "YOUR_API_KEY"}}
  ```

- **Terminal:** run `export AIXPLAIN_API_KEY=YOUR_API_KEY` in the shell that starts Claude Code.

If the key is set and the tools still fail, the key itself is probably wrong or expired. The server is PROD.

## Which tool to call

| Question | Call |
|---|---|
| Does X exist? What is it? | `search` with `query` |
| Price, host, supplier, status | `get_asset_details` with `asset_id` |
| How many X are there? | `search` with `query: ""` plus filters, read `stats.total` |
| What inputs does it take? | `list_asset_inputs` with `asset_id` |
| What actions does it have? | `list_asset_actions` with `asset_id` (for tools, see "Tool actions" below) |
| Try it once | `run` with `asset_id` and `inputs` (spends credits) |
| What filter values are valid? | `list_filters` (no arguments) |

`search` takes `query`, `asset_type`, `categories`, `developers`, `suppliers`, `hosts`, `function`, `zdr`,
`sort`, `page_number` (the first page is 0) and `page_size` (at most 100). Filters accept one value or
several, as an array or a comma-separated string.

`search` returns one block per asset type, each `{results: [...], stats: {total, pages_count, current_page}}`.

These actions work on any asset type from the id alone. Prefer them to the per-type variants (`search_*`,
`list_actions_*`, `list_inputs_*`, `run_*`), which do the same for one type.

### Counting

Pass an empty `query` as a wildcard and read `stats.total`. Add `page_size: 1` to skip rows you will not
read:

```
search(query: "", asset_type: "model", function: "LLM", page_size: 1)   → read model.stats.total
```

Use `function: "LLM"` for LLMs, not `categories: "LLM"`: many LLMs have no category, so the category misses
them. `function` takes codes such as `speech-recognition` or `translation`, not the label shown in results.

Filter by `hosts` or `developers` the same way to narrow a count ("how many hosted by OpenAI").

To answer "cheapest", "newest", or "most expensive", pass `sort`: `price_asc`, `price_desc` or
`newest` (default `relevance`). Price sorts do not apply to agents, and they mix per-token and per-request
prices, so compare the prices returned before naming the cheapest, and say whether you compared input or
output price. To help someone choose between models rather than look one up, use the model-selection skill.

Valid `categories` (from `list_filters`): LLM, Productivity, Marketing, Finance & Accounting, Utility,
Sales, Customer Support, Communication, Cybersecurity, Developer Tools, Search, Speech,
E-commerce & Payments, Analytics, Data & Storage, Language, Miscellaneous, Media & Creative,
Development, Image, Image Generation, Classification, Video, OCR, Guardrails, Audio, TTS, AI & LLMs. Call
`list_filters` for the current developer/host/supplier lists rather than guessing a name.

### Data retention

For "which models keep no data", filter with `zdr: "true"` (zero data retention). `false` means the provider
keeps data and `unknown` means it is not verified: never report `unknown` as safe. Only models carry it.

### Matching behavior

Matching is literal, so sentences often return nothing. Cut the request to 2–4 keywords before the first search:
"speech to text arabic" finds models where "speech to text model that supports arabic" finds none. If that
still returns nothing, retry with one distinctive word before saying the asset is absent.

A match is not proof. Check that `function` fits the request, and confirm a language in the asset's
`availableOptions` or description. If neither lists it, say it is not confirmed.

### Pricing has two shapes

Report whichever the tool returned; do not normalize one into the other.

- Per-unit assets: `{price, unit_type, unit_type_scale}` → "0.0018 per MINUTE"
- Token-priced LLMs: `{input_price, output_price}` → "0.000003 in / 0.000015 out per token"
- `null` or absent → say pricing is not listed.

Quote LLM prices from `search`: `get_asset_details` returns them as one `price` and a `priceRange`, without
saying which is input and which is output. It also spells the unit fields `unitType` and `unitTypeScale`.

For hosting, report `hosted_by`. It is often empty: then repeat the `search` with `hosts` set to the likely
provider (`hosts: "groq"`), and report that host only if the same asset comes back. Otherwise say
**“Hosting provider is not listed.”** Never infer a host from a model name, supplier, or price alone.

## Always finish the lookup

When the user asks about cost, host, supplier, function, or status, call `get_asset_details` on the
best match in the same response as the `search`. Do not stop at `search` and do not ask permission to
look up details. If several assets match strongly, detail the most relevant and name the others.

## After the lookup

Match the next step to what the user wants:

- **Information only:** answer and stop.
- **Try it once:** use `run` (see "Testing an asset").
- **Call it from their own code or client:** use the snippets below.
- **Connect an integration, or build an agent, knowledge base or guardrail:** search cannot do this. Continue
  with the aixplain-builder skill and pass it the `id`, `path` and `asset_type` you found, so it does not
  search again. If that skill is not installed, "Attach it to an agent" below covers models and tools; send
  integrations to https://docs.aixplain.com for the connect step.

## Turning a hit into code

Resolve the asset's `id`, `path`, and `asset_type` first. For web search, prefer the first-party aixplain Web Search tool when it meets the request. Then **call `list_asset_inputs`** and build the snippet from the real returned action and input names — `source_audio`, `text`,
`sourcelanguage`, whatever the asset actually declares. Only fall back to a `"<your input>"`
placeholder if it returns nothing usable. Never invent a parameter name.

Note which inputs are `required`, and which are `isFixed: true` with a single allowed value — a fixed
input should be emitted as that literal value, not as a choice for the user to fill in. Inputs with an
`availableOptions` list are enums: pick from it (language codes, for example) rather than free-texting.

### Tool actions

For a tool or integration, the server lists only a generic `run` action. For a tool, get the real action
names from the SDK:

```python
from aixplain import Aixplain

aix = Aixplain()
tool = aix.Tool.get("<id>")
print([a.name for a in tool.list_actions()])        # e.g. ['search']
print(tool.actions["<action>"].inputs)              # the fields that go in data
```

## Testing an asset

`run` spends the user's credits, and an agent also spends on everything it calls. Estimate the cost
(price × units, for example characters or minutes; 1 credit = $1), state it and get a yes first. An action that sends, writes or
deletes something also needs its own yes.

```
run(asset_id: "<model id>", inputs: {"text": "Good morning", "sourcelanguage": "en", "targetlanguage": "ar"})
run(asset_id: "<tool id>", inputs: {"action": "<action>", "data": {...}})
```

A missing input returns an error that names it. `run` is verified for models and tools (2026-12-31). For agents
and integrations, use the SDK.

To test the SDK call itself, write it from `list_asset_inputs` and run it in the shell:

```bash
inputs_file="$(mktemp)"
cat > "$inputs_file" <<'JSON'
{"<input name from list_asset_inputs>": "<value>"}
JSON
python3 - "$inputs_file" <<'PY'
import json
import sys

from aixplain import Aixplain

aix = Aixplain()  # reads AIXPLAIN_API_KEY (or TEAM_API_KEY) from the environment
with open(sys.argv[1], encoding="utf-8") as handle:
    inputs = json.load(handle)
r = aix.Model.get("<id>").run(**inputs)
print(r.status, r.data)
PY
rm -f "$inputs_file"
```

Never put the API key into the command: the SDK reads it from the environment, and a key on the command
line is visible to other local users in the process list. Write the inputs — including fixed marketplace
values — as a JSON object inside the quoted `<<'JSON'` heredoc, so quotes, `$` and backticks in a value
stay data and are never interpreted by the shell.

Report the real `status` and `data`.

### Python SDK

`run()` takes the input names as **keyword arguments** — not a positional dict. Use the exact `name`
values from `list_asset_inputs`:

```python
from aixplain import Aixplain
aix = Aixplain(api_key="YOUR_API_KEY")

# model — one kwarg per declared input (verified against Amazon Translate)
r = aix.Model.get("aws/amazon-translate/aws").run(
    text="Good morning", sourcelanguage="en", targetlanguage="ar")
print(r.status, r.data)          # SUCCESS  صباح الخير

aix.Tool.get("<id>").run(action="<action>", data={...})   # tool
aix.Agent.get("<id>").run(query="...")                   # agent
```

`Model.get("<id>").run({...})` with a positional dict raises `TypeError` — always kwargs.
Read the result off `r.status` and `r.data`.

`Model.get` / `Tool.get` also accept the supplier path (`"openai/whisper-large/groq"`), not just the id.
Integrations need a one-time connect (OAuth or API key) before they can run: hand over to the
aixplain-builder skill rather than emitting a one-line call.

### Attach it to an agent

This is usually what the user actually wants after finding a tool:

```python
from aixplain import Aixplain
aix = Aixplain(api_key="YOUR_API_KEY")

agent = aix.Agent(
    name="...",
    description="...",
    instructions="...",
    tools=[aix.Tool.get("<id>")],
).save()

agent.run(query="...")
```

### REST

Headers `x-api-key: YOUR_API_KEY` and `Content-Type: application/json`.

- model: `POST https://models.aixplain.com/api/v2/execute/<id>` — body from `list_asset_inputs`
- tool: `POST https://models.aixplain.com/api/v2/execute/<id>` — body `{"action": "<action>", "data": {...}}`
- agent: `POST https://platform-api.aixplain.com/v2/agents/<id>/run` — body `{"query": "..."}`

A response may return a `requestId` to poll: models and tools at
`GET https://models.aixplain.com/api/v2/data/<request_id>`, agents at
`GET https://platform-api.aixplain.com/sdk/agents/<request_id>/result`.

### MCP config for another asset

Models and tools are each individually available over hosted MCP — agents and integrations are not.
Endpoint: `https://models-mcp.aixplain.com/mcp/<id-or-URL-encoded-path>` (encode `/` as `%2F`).

Native streamable HTTP — Claude Code, VS Code, newer Cursor:

```json
{"mcpServers": {"<key>": {
  "type": "http",
  "url": "https://models-mcp.aixplain.com/mcp/<id>",
  "headers": {"Authorization": "Bearer YOUR_API_KEY", "Accept": "application/json, text/event-stream"}
}}}
```

stdio bridge — Claude Desktop and older clients without native remote MCP:

```json
{"mcpServers": {"<key>": {
  "command": "npx",
  "args": ["-y", "mcp-remote", "https://models-mcp.aixplain.com/mcp/<id>", "--header", "Authorization:${AUTH_HEADER}"],
  "env": {"AUTH_HEADER": "Bearer YOUR_API_KEY", "PATH": "/opt/homebrew/bin:/usr/bin:/bin"}
}}}
```

Pass the key via `env.AUTH_HEADER` and reference it as `Authorization:${AUTH_HEADER}` — a literal space
inside a single `mcp-remote` arg breaks it. On Apple Silicon `npx` is usually `/opt/homebrew/bin/npx`;
keep its directory on `PATH`.

## Answering

Lead with the direct answer — yes/no, or the number — then a short bulleted detail block: path,
function, price, host, supplier, status. When listing matches, give name plus path so the user can
identify the exact asset. Never paste raw tool JSON.
