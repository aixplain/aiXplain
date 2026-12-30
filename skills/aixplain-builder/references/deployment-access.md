# Deployment & access (REST, JS, OpenAI-compatible, API keys)

## Deploying agents

`agent.save()` **is** the deployment step — there is no separate `agent.deploy()`. Saving promotes the agent from `DRAFT` to `ONBOARDED`, giving it a persistent, autoscaling serverless endpoint on aiXplain's managed cloud, reachable by ID via the REST API below. For teams use `team.save(save_subcomponents=True)`.

After deploy, point the user to the app (everything moved from `console.`/`studio.` to **`app.aixplain.com`**):
- Dashboard — usage, latency, cost, run traces: `https://app.aixplain.com/dashboard`
- Marketplace: `https://app.aixplain.com/marketplace`
- API keys — Settings → API keys: `https://app.aixplain.com/team/settings?tab=api-keys`

To **open or edit the agent itself**, send the user to **aixplain Desktop** (`https://aixplain.com/one` — the docs call it "aixplain One on Desktop"): open **Agents** and select it, or ask **aixplain One** to run or change it. Always hand over the agent **ID** — there is no documented per-agent deep link such as `/build/<ID>/schema`, and no `studio.aixplain.com` / `console.aixplain.com` host survives. Studio is being replaced by aixplain Desktop, so don't offer a Studio link as the place to edit an agent.

### Two deployment modes

**Agents deploy with the aixplain OS**, so the same definition runs wherever that OS runs. The agent definition and its governance are identical in both modes; choose on data and infrastructure needs.

| Mode | Where it runs | Choose it for |
|---|---|---|
| **aixplain cloud** | The aixplain OS on aiXplain's managed cloud — **shared, in the US**, which is what you get at sign-up; or **dedicated** to your organization in a cloud region you pick (Enterprise) | Fastest path to production, autoscaling handled for you |
| **Private** | Your own aixplain OS on your infrastructure: on-prem, in your VPC, or air-gapped (Enterprise) | Data sovereignty, regulatory compliance, zero outbound connectivity |

> **Renamed, and a taxonomy correction.** The modes were "Cloud"/"On-prem" (and "Web" before that); they are now **aixplain cloud** and **Private**. **Dedicated is an option of the managed cloud, not of Private** — a dedicated single-tenant OS that aiXplain still runs for you is *aixplain cloud*, not a private deployment. "Edge" and "Hybrid" are no longer modes, and **Desktop is not a deployment mode** either. **aixplain One on Desktop** is the no-code *authoring* surface (`https://aixplain.com/one`) and the replacement for Studio, with **no SDK surface at all**: no flag, no class, nothing in `dir(Aixplain)` on 0.3.0. Don't invent an SDK API for it, and don't offer it as a place to deploy an agent.

A **private deployment** runs your own aixplain OS inside your network — install, updates, license validation and runtime are self-contained. It is arranged via aiXplain, **not toggled by an SDK flag**, and there is no documented per-deployment SDK config (e.g. custom backend URL).

- Containerized services on **Linux (Docker / Docker Compose) running on CPUs**, scaled out behind a load balancer. Add **GPU nodes only to host your own models**; how many depends on the models and the load.
- Air-gapped install ships as **signed offline bundles**; updates are signed patch bundles verified by **SHA-256** checksums; **perpetual licenses validate locally with no call-home**.
- Data, models, logs and telemetry stay in-network. Inference runs **in memory with nothing written to disk by default**, and prompts/responses are never used for training. The only opt-in exceptions that persist are **RAG embeddings** and **configured agent/session memory**, governed by RBAC and model-scoped keys.
- **Staff access only when you grant it.** On your servers aiXplain staff reach the environment only with your grant, to install, update and patch. (Earlier docs — and earlier versions of this file — said staff have *no* access at all; that was corrected upstream.)
- Supports data-residency / access-governance regimes (e.g. SDAIA, NCA, GCC data protection).
- Agents, tools and governance work as they do in the cloud. (The old "not all services are available on-prem" caveat was **dropped** upstream — still scope the deployment with aiXplain at `https://www.aixplain.com/contact`.)

### Before going live (cloud)

- Validate on representative **and adversarial** inputs, using the run traces.
- Add Inspectors for safety/quality/compliance checks, and cap each run with `agent.budget` (`references/agents.md`).
- Set access and quotas via API keys and rate limits (below).
- Keep retries and a **primary/secondary fallback chain** for model and tool failures, and set clear **termination criteria** so the loop can't run away.
- **Capture `requestId` on every call** so platform runs correlate with your own logs.

## REST API — run a deployed agent

**Two auth header schemes — this is the usual trip-up.** Same key, different header:

| Endpoints | Header |
|---|---|
| Model/agent execution, polling, discovery (everything below except uploads) | `x-api-key: YOUR_API_KEY` |
| File upload only (`/sdk/file/upload/temp-url`, `/sdk/file/upload-url`) | `Authorization: token YOUR_API_KEY` |
| MCP endpoints (`models-mcp.aixplain.com`) | `Authorization: Bearer YOUR_API_KEY` (agent MCP also accepts `x-api-key`) |

> ⚠️ **Docs/SDK conflict on the upload header.** The REST page now shows `x-api-key` on `/sdk/file/upload/temp-url`; the installed SDK sends `Authorization: token <key>` (`aixplain/v2/upload_utils.py`, re-verified on 0.3.0). `token` is the form that is known to work — use it, and treat `x-api-key` there as unconfirmed.

Requests with a body also need `Content-Type: application/json`. The key is the **workspace (team)** key — keep it server-side.

Agent runs are always asynchronous: `POST` returns a polling URL, `GET` it until done. Auth header is `x-api-key`.

```bash
# 1. Submit
curl -X POST 'https://platform-api.aixplain.com/v2/agents/<AGENT_ID>/run' \
  -H 'x-api-key: YOUR_API_KEY' -H 'Content-Type: application/json' \
  -d '{"query": "What is 5 + 5?", "sessionId": "user_123_session"}'
# -> {"requestId": "...", "data": "https://platform-api.aixplain.com/sdk/agents/<REQUEST_ID>/result"}

# 2. Poll the URL returned in "data"
curl -X GET 'https://platform-api.aixplain.com/sdk/agents/<REQUEST_ID>/result' \
  -H 'x-api-key: YOUR_API_KEY'
# -> {"completed": true, "status": "SUCCESS", "data": {"output": "10", "session_id": "...", ...}}
```

- `query` must be **top-level** (`{"data":{"query":...}}` fails with `query should not be empty`).
- Optional top-level run params: `maxTokens`, `maxIterations`, `outputFormat` (`text`|`markdown`|`json`).
- Answer is in `data.output`, every model/tool call in `data.steps`. Poll while `status == "IN_PROGRESS"`; stop on `SUCCESS`/`FAILED`.

**Multi-turn, three ways:**

1. **Server-managed sessions (the REST form of `aix.Session`).** `POST /v1/sessions` with `{"agentId", "name"}` → the response's `id` is the session id. Then `POST /v1/sessions/<SESSION_ID>/messages` with `{"role": "user", "content": "..."}`, which returns a `requestId` you poll at `/sdk/agents/<REQUEST_ID>/result` as above. `GET /v1/sessions/<ID>/messages` returns the transcript; `DELETE /v1/sessions/<ID>` removes it. Base host is `platform-api.aixplain.com` — note the `/v1` prefix, not `/v2`.
2. **`sessionId` on the run body** — still accepted (it is also the one optional input on the agent MCP tool).
3. **Client-side `history`** — send an array of `{"role","content"}` turns on each run and keep no server state.

Python (requests) polling loop:

```python
import requests, time
H = {"x-api-key": API_KEY, "Content-Type": "application/json"}
start = requests.post(f"https://platform-api.aixplain.com/v2/agents/{AGENT_ID}/run",
                      headers=H, json={"query": "Summarize this ticket."}, timeout=30).json()
poll_url = start["data"]
while True:
    res = requests.get(poll_url, headers=H, timeout=30).json()
    if res.get("completed"):
        print(res["data"]["output"]); break
    time.sleep(2)
```

Equivalently, build the poll URL from `requestId` — `f"https://platform-api.aixplain.com/sdk/agents/{start['requestId']}/result"` resolves to the same path, and you want `requestId` in your logs anyway. For **models**, keep polling the exact URL returned in `data`: the polling host and version (`/api/v1/data/` vs `/api/v2/data/`) vary by service, and an in-flight model poll returns a bare `{"completed": false}` with no progress metadata.

## REST API — run a model directly

One execute endpoint for all modalities. Base `https://models.aixplain.com`.

```bash
# the path segment is an asset ID or a URL-ENCODED asset path — both work
curl -X POST 'https://models.aixplain.com/api/v2/execute/openai%2Fgpt-4o-mini%2Fopenai' \
  -H 'x-api-key: YOUR_API_KEY' -H 'Content-Type: application/json' \
  -d '{"text": "What is 2 + 2?"}'
```

If the response has `"completed": true`, the result is in `data`. If `data` is a URL, poll that exact URL (host/version can vary per service) until completed. A successful call also returns `details` (the provider's message objects), `usage`, `usedCredits`, `runTime` and `asset` (`{assetId, id}`). Other inputs: LLM gen params as **top-level** fields next to `text` (`max_tokens`, `temperature`); chat `text` as a `[{role,content}]` array; vision via a `content` array with `image_url.url` parts (public URL or `data:` base64); TTS `text`; ASR `language` + `source_audio` URL (the response adds `confidence` and `details.segments`); SSE streaming with `"stream": true` (ends with `data: [DONE]`); provider-raw via `"options": {"includeRawData": true}` (read the **top-level** `rawData`).

Discover a model's parameters: `GET https://platform-api.aixplain.com/v2/models/<MODEL_ID>` (returns a `params` array with name/required/dataType/availableOptions/defaultValues). This is the source of truth for what a model accepts — check it before assuming a field exists. (It was `/sdk/models/<ID>` in earlier docs; `/v2/models/<ID>` is what the current page documents.)

### SSE streaming (LLMs)

Add `"stream": true` to the execute body to get tokens as Server-Sent Events instead of one final response. Each event is a `data:` line carrying an OpenAI-style `chat.completion.chunk`; read incrementally from `choices[0].delta.content`. The last non-`[DONE]` event carries `usage` totals, and the stream terminates with `data: [DONE]`.

```
data: {"choices":[{"index":0,"delta":{"content":"1"},"finish_reason":null}]}
data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}
data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}
data: [DONE]
```

## JavaScript / TypeScript

```javascript
const res = await fetch(`https://platform-api.aixplain.com/v2/agents/${AGENT_ID}/run`, {
  method: "POST",
  headers: { "x-api-key": API_KEY, "Content-Type": "application/json" },
  body: JSON.stringify({ query: "What is the weather today?", sessionId: "user_123" }),
});
const { data: pollUrl } = await res.json();              // data = polling URL
// then GET pollUrl with the same x-api-key header until { completed: true }
```

## OpenAI-compatible API

Use an aiXplain agent or model as a drop-in OpenAI client.

```python
from openai import OpenAI
client = OpenAI(api_key="YOUR_AIXPLAIN_API_KEY", base_url="https://models.aixplain.com/api/v1")
r = client.chat.completions.create(
    model="openai/gpt-4o-mini/openai",      # the asset PATH; an asset ID also works
    messages=[{"role": "user", "content": "How do I create an agent?"}],
)
print(r.choices[0].message.content)
```

> **Changed.** The docs now settle on base URL `https://models.aixplain.com/api/v1` with an **asset path** as `model`; the older `https://api.aixplain.com/v1` + bare-ID form is gone from the docs. If a call 404s, try the other form and confirm against the asset card in `https://app.aixplain.com`. The documented examples are **LLMs**; an agent via this endpoint is not shown — use the agent REST or MCP routes below.

## Upload a local file (REST)

The execute endpoints take URLs, not file bytes. Upload first (note: file-upload endpoints use `Authorization: token YOUR_API_KEY`, **not** `x-api-key`):

1. `POST https://platform-api.aixplain.com/sdk/file/upload/temp-url`, **form-encoded** (`Content-Type: application/x-www-form-urlencoded`, body `contentType=audio/wav&originalName=greeting.wav`) → `{name, key, uploadUrl, downloadUrl, headers}`
2. `PUT` the file bytes to `uploadUrl` with the same `Content-Type` you declared (the SDK sends this with redirects disabled)
3. Pass `downloadUrl` to the model/agent.

```python
import requests
UP = {"Authorization": f"token {API_KEY}"}          # upload only — NOT x-api-key (see the flag above)
u = requests.post("https://platform-api.aixplain.com/sdk/file/upload/temp-url", headers=UP,
                  data={"contentType": "audio/wav", "originalName": "greeting.wav"},  # form-encoded
                  timeout=30).json()                # -> {name, key, uploadUrl, downloadUrl, headers}
with open("greeting.wav", "rb") as f:
    requests.put(u["uploadUrl"], headers={"Content-Type": "audio/wav"},   # same type you declared
                 data=f.read(), allow_redirects=False, timeout=120).raise_for_status()
r = requests.post("https://models.aixplain.com/api/v2/execute/<ASR_MODEL_ID>",
                  headers={"x-api-key": API_KEY, "Content-Type": "application/json"},
                  json={"language": "en", "source_audio": u["downloadUrl"]}, timeout=120).json()
```

From Python the SDK wraps this: `FileUploader(api_key=aix.api_key).upload(file_path, is_temp=True, return_download_link=True)` (use `return_download_link=True` to get a browser-clickable URL, not a raw `s3://` path).

| File type | Limit |
|---|---|
| Audio | 50 MB |
| Image | 25 MB |
| Documents (`application/*`) | 25 MB |
| Video | 300 MB |
| Database (`.db`, `.sqlite`, `.sqlite3`) | 300 MB |
| Anything else | 50 MB |

A model can impose tighter format/length limits of its own — check its marketplace card.

## MCP server access

Any marketplace **model or tool** is reachable as a hosted MCP server — one PAYG key covers every asset the key can reach. **Agents now have one too**, on a different path (see *Agents over MCP* below). Earlier notes here said agents had no MCP server; that is no longer true.

**Endpoint (models & tools):** `https://models-mcp.aixplain.com/mcp/<ASSET_ID_OR_ENCODED_PATH>`

| Form | Example |
|---|---|
| Asset ID | `.../mcp/6646261c6eb563165658bbb1` |
| URL-encoded path (canonical) | `.../mcp/openai%2Fgpt-4o-mini%2Fopenai` |
| Raw slash path (also works) | `.../mcp/openai/gpt-4o-mini/openai` |

Underscore-substituted paths (`openai_gpt-4o-mini_openai`) do **not** work. Auth on every request: `Authorization: Bearer <KEY>` plus `Accept: application/json, text/event-stream`.

**Direct HTTP (Streamable HTTP)** — Claude Code, VS Code, newer Cursor. One entry per asset:

```json
{"mcpServers": {"gpt4o_mini": {
  "url": "https://models-mcp.aixplain.com/mcp/openai%2Fgpt-4o-mini%2Fopenai",
  "headers": {"Authorization": "Bearer <AIXPLAIN_APIKEY>",
              "Accept": "application/json, text/event-stream"}}}}
```

Claude Code one-liner: `claude mcp add --transport http <name> <url> --header "Authorization: Bearer <key>"`.

**Stdio bridge (`mcp-remote`)** — Claude Desktop and older Cursor read `claude_desktop_config.json`, which only accepts `command` servers, so they need a local proxy. Requires Node 18+:

```json
{"mcpServers": {"gpt4o_mini": {
  "command": "npx",
  "args": ["-y", "mcp-remote",
           "https://models-mcp.aixplain.com/mcp/openai%2Fgpt-4o-mini%2Fopenai",
           "--header", "Authorization:${AUTH_HEADER}"],
  "env": {"AUTH_HEADER": "Bearer <AIXPLAIN_APIKEY>",
          "PATH": "/opt/homebrew/bin:/usr/bin:/bin"}}}}
```

> A literal space inside an `args` entry (`"Authorization: Bearer ..."`) breaks `mcp-remote` — that's why the value lives in `env.AUTH_HEADER`. Keep `npx`'s directory on `PATH` (usually `/opt/homebrew/bin` on Apple Silicon).

Rule of thumb: if the client's config takes a `url`, use direct HTTP; if it takes `command`/`args`, use the bridge.

Building your own client: the endpoint returns **SSE-formatted** JSON-RPC responses, so parse the `data:` line. Always call `tools/list` first — the tool name is dynamic (e.g. `GPT-4o Mini (669a63646eb56306647e1091)` for a model, `search` for Tavily) and input schemas vary per asset. An empty `tools/list` means the asset has no MCP-exposed actions; `404` means the path/ID isn't MCP-enabled (try the asset ID); `401` means the `Authorization: Bearer` header is missing or the key is wrong.

aiXplain's own **Marketplace Search** tool (`6960f934f316da19e5f22494`) is itself MCP-exposed, so a client can discover assets conversationally and then wire up whatever it finds.

### Agents over MCP

Every deployed agent is served as its own MCP server with **exactly one tool**. Different path from models/tools — note the `/agent/` segment:

```json
{"mcpServers": {"my_agent": {
  "url": "https://models-mcp.aixplain.com/agent/mcp/<AGENT_ID>",
  "headers": {"Authorization": "Bearer <AIXPLAIN_APIKEY>",
              "Accept": "application/json, text/event-stream"}}}}
```

- **The 24-character agent ID only.** `supplier/agent-name` path identifiers work for models and tools but are rejected for agents.
- `x-api-key: <KEY>` works in place of `Authorization`; the `Accept` header is **mandatory** — omit it and the server returns **406**.
- `tools/list` returns one tool named after the agent's path (e.g. `aixplain/copywriter/aixplain`), taking `query` (required) and `sessionId` (optional, continues a server-managed session).
- The server blocks until the run finishes, then answers with `content: []` and the result in `structuredContent` → `{"status", "data", "requestId"}`. **The answer is `structuredContent.data`** — clients that render only `content` will show an empty tool result.

## API keys & least-privilege

Keys come from Team settings → API keys (`https://app.aixplain.com/team/settings?tab=api-keys`); the full key is shown once. Max 10 per workspace; keys are workspace-specific and cannot be moved between workspaces.

> **The snippet below silently needs an *admin* key.** Only Owners/Admins can create admin keys, and only an admin key can set limits on or inspect other keys — a member key calling `APIKey.search()` raises `Forbidden`. The trade-off: **admin keys cannot run inference**, so you need two clients (`aix` = member key for runs, `aix_admin` = admin key for governance). Members can still call `get_usage_limits()` on their own key.

```python
from datetime import datetime
from aixplain.v2 import APIKey, APIKeyLimits, TokenType   # also: from aixplain.v2.api_key import ...

# Admin key: create a member key with per-asset + global limits, a budget and an expiry
new_key = aix_admin.APIKey(
    name="member-key-prod",
    asset_limits=[APIKeyLimits(
        model="6646261c6eb563165658bbb1",          # asset ID or path
        token_per_minute=300_000, token_per_day=144_000_000,
        request_per_minute=60, request_per_day=28_800,
        token_type=TokenType.OUTPUT,               # INPUT | OUTPUT | TOTAL; omit = input+output
    )],
    global_limits=APIKeyLimits(token_per_minute=100, token_per_day=1000,
                               request_per_minute=100, request_per_day=1000),
    budget=1000,                                   # total credits; raise the value to top up
    expires_at=datetime(2030, 1, 1),               # omit for a non-expiring key
).save()

# Edit an existing key — by ID, or by the key string itself
key = APIKey.get("your-api-key-id")
key = aix_admin.APIKey.get_by_access_key("TARGET_MEMBER_API_KEY")   # when you hold the secret, not the ID
print(key.id, key.name, key.is_admin, key.global_limits, key.asset_limits)
key.asset_limits = [APIKeyLimits(model="669a63646eb56306647e1091", request_per_minute=2)]
key.save()

aix_admin.APIKey.search()          # list every key in the workspace — admin only (APIKey.list() returns the bare list)

# Shorthand setters — edit one cap without rebuilding APIKeyLimits, then save()
key.set_request_per_minute(2, model="669a63646eb56306647e1091")   # model=None targets the GLOBAL limits
key.set_token_per_day(1_000_000)
key.save()
```

> The setters only *mutate* an existing per-asset entry: `set_*(value, model=…)` for a model with no row in `asset_limits` raises `ResourceError: Limit for model … not found in the API key`. Add the row with `APIKeyLimits(model=…)` first.

Global and per-asset limits are **both** enforced — whichever is stricter bites first; global does not override per-model. Enforcement lives in the **Access layer inside AgenticOS** and covers every invocation path (REST, SDK, an agent's backbone LLM including team agents, and multi-agent pipelines), so capping a model caps it workspace-wide. Over-limit requests are **rejected immediately, not queued**, and limit changes take effect at the **start of the next timeframe** (next minute / next day).

Monitor usage: `aix.APIKey.get_usage_limits()` or `get_usage_limits(model=MODEL_ID)` (use IDs, not paths) → `APIKeyUsageLimit` rows with `daily_request_count/limit`, `daily_token_count/limit`, `model`. The row with `model=None` is the **global scope**; all-`None` counts just mean no global cap is configured — ignore it unless you set one.

> **Two usage calls, easy to confuse.** `APIKey.get_usage_limits()` is a **classmethod** — it always reports the key that authenticated the client. `key.get_usage()` is an **instance** method reading *that* key's usage, which is how an admin inspects a member key it fetched with `get()` / `get_by_access_key()`. Both return the same `APIKeyUsageLimit` rows.

| HTTP | Meaning |
|---|---|
| `400` | Malformed body or missing field — e.g. `query` nested under `data` → `{"message":["query should not be empty"],…}` |
| `401` | Bad/missing key on a **model** call → `{"error":"Invalid api key. Please generate a new api key and try again."}` |
| `403` | Bad/missing key on an **agent** call → `{"message":"Forbidden resource",…}` (different code from the model path — don't match on 401 alone) |
| `406` | Agent MCP call without the `Accept: application/json, text/event-stream` header |
| `429` / `497` / `498` | A request, token or credit limit on the key was reached (`497` is aiXplain's per-minute cap). Back off, or have an Admin raise the key's limits. |
| `492` | The input URL could not be downloaded → `{"error":"err.invalid_input_data_or_input_url"}` |

⚠️ **A `2xx` does not mean success.** A model call can return HTTP **201** with `"status": "FAILED"` when the provider rejects the input, and an async run can finish `FAILED` long after a clean submit. Always check the final `status`, never just the HTTP code.

Error-string triage: `Invalid API key` = deleted/expired/mistyped or wrong workspace; `Rate limit exceeded` = admin-key limits or too much concurrency (back off); `err.not_enough_balance` (previously surfaced as `Insufficient credits`) = top up the workspace; `Forbidden` on `aix.APIKey.search()` = you are using a member key, not an admin key.

## Credits & billing

1 credit = $1 USD. Models/tools/integrations bill at vendor rates (0% margin). Deployed **agents** add a 20% markup over the sum of model + tool calls (covers orchestration, the planner/orchestrator/inspector micro-agents, memory, validation). So 0.50 credits of LLM calls + 0.10 of tool calls = 0.72 charged. Track spend via `response.used_credits` or the transaction history at `https://app.aixplain.com/team/settings?tab=usage`; top up at `?tab=billing`. An empty balance refuses runs with `err.not_enough_balance`.

## What the v2 SDK does NOT cover

The unified `aix.*` client (`from aixplain import Aixplain`) is agent/model/tool-centric. **Pipelines, fine-tuning, benchmarking, and datasets/corpora have no v2 API.**

They used to be reachable through the legacy v1 factories, but **v1 is gone as of SDK `0.3.0`** (now released) — `0.2.48` was the last release that shipped it (`aixplain._compat.LAST_V1_RELEASE` / `V1_REMOVED_IN`). Verified on 0.3.0: those import paths (`aixplain.v1`, `.factories`, `.modules`, `.enums`, `.decorators`, `.base`, `.processes`) raise a `ModuleNotFoundError` whose message names the v2 replacement instead of failing bare. Do **not** hand a user v1 factory code: on 0.3.0+ it cannot run, and on 0.2.48 it only buys time. If they genuinely need the old behaviour today, the honest answer is to pin `pip install 'aiXplain==0.2.48'` and plan the port — the map is **MIGRATION.md** (`https://github.com/aixplain/aiXplain/blob/main/MIGRATION.md`), which is not shipped inside the wheel.

So for these four capabilities, route the user to a surface that still exists:

| Want | Do this instead |
|---|---|
| **Pipelines** | Build visually in Studio (`https://app.aixplain.com/studio`) and run by ID, or compose the steps as a **team agent** — the v2-native way to do multi-step work. |
| **Fine-tuning / benchmarking** | Studio / platform UI; there is no v2 SDK surface. |
| **Datasets / corpora** | Upload as `aix.File` assets or index the content into a knowledge base (`references/knowledge-memory.md`). |

> ⚠️ **Studio is being replaced by aixplain Desktop, but pipelines, fine-tuning and benchmarking have no confirmed Desktop equivalent yet.** Keep sending users to Studio for those three and say it is the legacy surface — don't invent a Desktop path for them.

## v1 → v2 migration

Use `from aixplain import Aixplain; aix = Aixplain(api_key=...)`, then `aix.Agent` / `aix.Model` / `aix.Tool`. Anything written against the v1 factories has to move before `0.3.0`.

```python
# BEFORE (v1, removed in 0.3.0) — the old factory calls, for recognition only:
#     ModelFactory.get("669a63646eb56306647e1091")
#     AgentFactory.create(name="Researcher", description="Finds facts", llm=llm)

# AFTER — v2 client
from aixplain import Aixplain
aix   = Aixplain(api_key="YOUR_API_KEY")
agent = aix.Agent(name="Researcher", description="Finds facts",
                  llm=aix.Model.get("669a63646eb56306647e1091")).save()
```

Rough map: `AgentFactory.create` → `aix.Agent(...).save()` · `ModelFactory.get` → `aix.Model.get` · `PipelineFactory` → no replacement (see the table above). MIGRATION.md has the full list.

**Two more 0.3.0 renames, verified by introspection:** `aix.Utility` is **removed** (no longer in `dir(Aixplain)`; `from aixplain.v2 import Utility` raises `ImportError`), and `aix.Resource` is **deprecated in favour of `aix.File`** — `aixplain.v2.Resource is aixplain.v2.File` is now `True`, and touching it emits `DeprecationWarning: aixplain.v2.Resource is deprecated; use aixplain.v2.File instead`. Write `aix.File` in new code.

> The repo enforces this in CI: a guard test rejects any shipped markdown whose snippet imports a removed v1 path, on the grounds that *"a snippet nobody can run is worse than no snippet."* Keep v1 import lines out of skill content.
