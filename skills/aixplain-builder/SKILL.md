---
name: aixplain-builder
description: Build, run, and deploy anything on the aiXplain platform with the Python SDK and REST/JS/OpenAI-compatible APIs — AI agents and multi-agent teams, direct model inference (LLMs, speech-to-text/Whisper, translation, vision, embeddings), knowledge bases and RAG, tools and integrations (Slack, Gmail, databases, MCP, custom Python functions), runtime governance/inspectors, memory, and serverless deployment. Use this whenever the user mentions aiXplain (aixplain/aiXplain), the `aixplain` SDK, `from aixplain import Aixplain`, `aix.Agent`/`aix.Model`/`aix.Tool`, an aiXplain API key, aixplain Desktop, aixplain One, Studio, the marketplace, or asks to build/run/deploy an agent, transcribe audio, run a model, set up RAG, or wire an integration on aiXplain — even when they don't name every component explicitly.
metadata: {"requires": {"env": ["AIXPLAIN_API_KEY"], "bins": ["python3", "pip"]}}
---

# aiXplain Builder

Design, run, and deploy everything the aiXplain SDK supports: agents and team agents, direct model inference, knowledge bases / RAG, tools and integrations, runtime governance, memory, and the access APIs. This skill is the single source of truth — every snippet here is verified against **aiXplain SDK v0.3.0** (the unified v2 `Aixplain` client) and live SDK introspection.

## Audience & self-containment

Used on behalf of **both non-developers and developers**. So:

- **Do the technical work yourself.** Write and run the code; don't hand the user a traceback. Diagnose it, fix it, and report in plain language: what happened, what you did, what's next.
- **This skill is authoritative.** Use its snippets as written; don't redirect the user to GitHub or the SDK source. If a snippet here fails against the installed SDK, the skill is wrong, not the user — fix it, then consider the "Report aiXplain issues" habit below.
- **Lead with the result and the asset's name + ID**, not the implementation — then say where to open it (see step 7). Keep full code available for developers who want it.

## Setup

Install/upgrade first, then initialize the client:

```bash
python3 -m pip install --upgrade aixplain
```

```python
import os
from aixplain import Aixplain

aix = Aixplain(api_key=os.environ["AIXPLAIN_API_KEY"])   # or Aixplain() if AIXPLAIN_API_KEY / TEAM_API_KEY is exported
```

If `AIXPLAIN_API_KEY` isn't set, ask the user for it (or to add it to a `.env`) — get one at https://app.aixplain.com/team/settings?tab=api-keys. Most operations spend credits (1 credit = $1); say so before running anything billable for a non-developer.

## Pick the right tool for the job

| The user wants to… | Build a… | Reference |
|---|---|---|
| Reason over a goal, call tools, multi-step work | **Agent** | `references/agents.md` |
| Coordinate several specialists / a workflow | **Team agent** | `references/agents.md` |
| Just run a model once (LLM, transcription, translation, vision) | **Direct model call** | `references/models.md` |
| Answer from private documents | **Knowledge base + agent (RAG)** | `references/knowledge-memory.md` |
| Connect Slack/Gmail/DB/MCP, or wrap a Python function | **Tool / integration** | `references/tools-integrations.md` |
| Enforce a policy at runtime (safety, PII, format) | **Inspector** | `references/governance.md` |
| Remember across turns / sessions / agents | **Session or shared memory** | `references/knowledge-memory.md` |
| Call a deployed asset over HTTP/JS/OpenAI client | **REST / access API** | `references/deployment-access.md` |
| Update, or export-as-code, an existing/deployed agent | **agent lifecycle** | `references/agents.md` |
| Multi-turn conversation state | **Session** | `references/agents.md` |
| Package reusable instructions, or fire an agent on a schedule/event | **Skill / Trigger** | `references/agents.md` |
| Measure or score agent quality offline | **Eval + Metric** | `references/evaluation.md` |
| Analyze a very long document / oversized context | **RLM** | `references/models.md` |
| Inspect a run: steps, cost, live progress, dashboard | **Tracing** | `references/tracing.md` |
| A ready-made recipe to adapt | — | `references/patterns.md` |

What's new in this release — and what changed in previous ones — is in `CHANGELOG.md`.

Read the relevant reference file before writing code for that domain — they hold the exact signatures, IDs, and gotchas.

> ### ⚠️ Moved or removed as of SDK 0.3.0 — do not write these
> Older code (and some still-published docs) use forms that now fail — several of them **silently**:
> - `aix.Utility` → **removed in 0.3.0**. Wrap Python functions with `aix.Tool` instead; see `references/tools-integrations.md`.
> - `aix.Resource` → **deprecated in 0.3.0** in favour of `aix.File` (it still works, but emits a `DeprecationWarning`).
> - `File.url` → **gone in 0.3.0**; use `file.get_signed_url()`. `File.create_from_file()`, the `file_path=` alias and `relative_path` are also removed, and `File.__init__` no longer takes `is_temp` — but `FileUploader.upload(..., is_temp=True)` still does, so the upload snippet below is unchanged. `File.delete()` now **exists** (it refuses non-root children).
> - `from aixplain.factories import …` and any other **v1** path → **gone**: v1 was removed in `0.3.0` (`0.2.48` was the last release shipping it). Never hand a user `aixplain.factories` code.
> - `from aixplain.v2.inspector import InspectorAction, EvaluatorConfig, …` → **removed from v2**. Build guardrails as `aix.Inspector(action="abort", metric={...})` with plain strings/dicts. See `references/governance.md`.
> - `from aixplain.v2.file import FileUploader` → **dead**. Canonical is now `from aixplain.v2 import FileUploader` (also re-exported from `aixplain.v2.upload_utils`); `aixplain.v2.file` hosts the `File` resource instead.
> - `model.inputs.get_required_parameters() / get_all_parameters() / reset_parameter() / reset_all_parameters()` → renamed to `.required`, `dict(.items())`, `.reset(k)`, `.reset()`.
> - 🔇 `agent.max_iterations = N` after construction is a **no-op** — set `agent.budget.max_iterations = N`.
> - 🔇 `generate_session_id()` / `create_session()` are **gone**, and `session_id=` passed to `run()` is **silently stripped** (you get a stateless run, no error). Use `aix.Session` — see `references/agents.md`.

> ### 🔬 Field-verified runtime gotchas (silent — not in the docs, not visible in signatures)
> Observed in live runs. The SDK accepts all of these without error, so only behaviour reveals them:
> - `agent.save()` **resets `agent.llm` to the platform default** — re-assert the model *after* saving and verify it stuck, or your model choice silently reverts.
> - `Budget(max_cost=…)` was field-verified as accepted and persisted but **not enforced** — though the 0.3.0 docs now show it blocking. Unresolved; bound runs with `max_duration_seconds` / `max_iterations` until re-tested. See `references/agents.md`.
> - aiR index search: pass **`num_results`**. `top_k` is shown in the docs (and emitted by the SDK's own `rlm.py`) but is **silently ignored** — confirmed in live testing: with a limit of 1, `top_k` returned 5 records and `num_results` returned 1.
> - aiR `search` records carry only `text`, `score`, `metadata` — **no `id`**. Use the **`query`** action when you need record IDs. See `references/knowledge-memory.md`.
> - `model.as_tool()` **breaks video input** (the payload gets wrapped in a list) — call the model directly for video instead of attaching it to an agent.
> - Marketplace search is keyword-based: **sentence-style queries return nothing**. `speech to text model that supports arabic` → 0 results; `speech to text arabic` → 10. Use 2-4 keywords and drop filler words.

> **Not in the v2 SDK:** pipelines, fine-tuning, benchmarking, and datasets/corpora. Use Studio for these, or a **team agent** for multi-step work. (Studio is being replaced by aixplain Desktop; these areas have no confirmed Desktop equivalent yet.) See `references/deployment-access.md § What the v2 SDK does NOT cover`.

## Workflow for building an agent

1. **Plan, then confirm.** State the agent's name, description, instructions, which tools/integrations, and single vs. team. Wait for approval before building anything billable.
2. **Search before hardcoding.** `aix.Tool.search(...)`, `aix.Model.search(...)`, `aix.Integration.search()["results"]`. Keep queries to **2-4 keywords** — sentence-style queries return nothing. Never say "not available" without searching. IDs in the reference tables can drift — if one 404s, search by name. (If the `marketplace-search` MCP tools are available, they're the faster path for browsing the catalog.)
3. **Create tools and scope them.** For every tool, narrow `allowed_actions` to the minimum the task needs — the default (all actions) over-privileges the agent and hurts its reasoning. See `references/tools-integrations.md`.
4. **Build the agent.** Omit `llm` unless the user asks for a specific model (the platform default is good). Set `output_format` and, for JSON, `expected_output`.
5. **Save = deploy.** `agent.save()` (or `team.save(save_subcomponents=True)`) promotes `DRAFT → ONBOARDED` and gives a persistent endpoint. There is no separate `deploy()`.
6. **Run and verify.** `agent.run(query=...)`, read `.data.output`. Inspect `.data.steps` if it misbehaves.
7. **Hand it over.** The agent is saved in the user's workspace. Tell them: open **Agents** in **aixplain Desktop** and select it, or ask **aixplain One** to run or change it — and always give the agent **ID**. Analytics: `https://app.aixplain.com/dashboard`. API keys: `https://app.aixplain.com/team/settings?tab=api-keys`.

## Conventions that apply everywhere

- **Resilient runs:** sync via `.run(...)`; async via `.run_async(...)` then `.sync_poll(url)` (blocks, returns the same shape) or manual `.poll(url)` until `.completed`.
- **Reading results:** agents → `response.data.output`, `.status`, `.data.steps`, `.data.execution_stats`; models → `response.data`, `.status`, `.usage`, `._raw_data`.
- **Unique names:** if `save()` raises `name_already_exists`, ask the user: update the existing asset or create under a new name. Appending `int(time.time())` to a name keeps demos unique.
- **Don't invent credentials or IDs.** Ask the user for required inputs (DB URLs, API tokens). Use placeholders only when clearly labeled.

## Passing local files to aiXplain

Models/agents/tools take **URLs**, not local paths. Upload first and pass the returned URL:

```python
from aixplain.v2 import FileUploader
url = FileUploader(api_key=os.environ["AIXPLAIN_API_KEY"]).upload(
    "/path/to/file.mp3", is_temp=True, return_download_link=True)   # download link, not raw s3://
```

Use `return_download_link=True` so the URL is browser-accessible. Size limits: audio 50 MB, image/documents 25 MB, video/database 300 MB. (For `.html`/`.zip` outputs the SDK's MIME detector can mislabel the extension — set the right content type when it matters.)

## Report aiXplain issues (habit)

When you hit a quirk that is clearly **aiXplain-caused** (not the user's code/config) — an advertised action that always fails, a documented parameter the backend ignores, a connector requesting too few scopes — offer to file an issue at https://github.com/aixplain/aiXplain. Reproduce it first to confirm the cause is on aiXplain's side, draft the title/body, and **get the user's approval before posting** (the repo is public). Redact API keys, emails, and asset/account IDs; keep the repro generic. Include SDK version, asset type, a minimal repro, and expected vs. actual behavior.

## External links

- Docs: https://docs.aixplain.com · Dashboard: https://app.aixplain.com/dashboard · Keys/billing: https://app.aixplain.com/team/settings?tab=api-keys · Pricing: https://aixplain.com/pricing
- Agents are opened and edited in **aixplain Desktop** (Agents → select the agent), or through **aixplain One**. Studio (`https://app.aixplain.com/studio`) still hosts pipelines, fine-tuning and benchmarking.
