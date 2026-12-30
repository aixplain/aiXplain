# Changelog — aixplain-builder

What changed in this skill, newest first. Each entry records the **aiXplain SDK version** and the **`sdk-documentation` commit** the content was derived from and verified against, so any release can be traced back to its sources.

Maintained with `tooling/refresh_skill.py` (see `tooling/README.md`): `check` detects drift, `publish` ships the loadable skill.

---

## 2026-12-30 — SDK 0.3.0, aixplain Desktop, and two snippets that crashed
**SDK 0.2.48 → [`0.3.0`](https://github.com/aixplain/aiXplain)** · **docs [`08b299e`](https://github.com/aixplain/sdk-documentation/commit/08b299e)** · 57 doc changes, 20 API diffs

The first refresh driven partly by an **end-to-end test against PROD** rather than by docs alone. That test found two snippets in this skill that fail the moment a user runs them — the kind of defect no amount of signature introspection catches.

### Fixed — two snippets that failed in a live run
- **The knowledge-base search example raised `KeyError: 'id'`.** `search` records carry only `text`, `score` and `metadata`; the id lives on the **`query`** action. Both examples now use `query`, and the `search` vs `query` distinction is called out at the top of the actions table. Upstream fixed the same bug in their docs ([`bb0935d`](https://github.com/aixplain/sdk-documentation/commit/bb0935d)); for anyone stuck on `search`, the id can also be recovered from `metadata.splitter_metadata.source_id` / `split_id`.
- **The translation example returned 403.** `google/cloud-translation` fails `PERMISSION_DENIED` on PROD through both the SDK and MCP, with multiple keys, while still listed as onboarded. Replaced with `aws/amazon-translate/aws`, which the test ran successfully.

### Changed — Studio is being replaced by aixplain Desktop
Agents are now opened and edited in **aixplain Desktop** (Agents → select the agent) or through **aixplain One**; API keys live at Settings → API keys. Confirmed by the docs ([`925af39`](https://github.com/aixplain/sdk-documentation/commit/925af39), [`dfa8b03`](https://github.com/aixplain/sdk-documentation/commit/dfa8b03)), not just by the product report. Studio pointers remain **only** where no Desktop equivalent is confirmed — pipelines, fine-tuning, benchmarking, the Evolver, and the knowledge-base connect dialog — each marked as such.

### Added — new in SDK 0.3.0 (all with usage examples)
- **Static graph orchestration** — `Agent(graph=…, graph_version=…, strategy=…)` over the new `aixplain.v2.graph` module (`AgentNode`, `Edge`, `Condition`, `ConditionalNode`). The largest new capability in 0.3.0; see `references/agents.md` for the node table, validation rules, and the two gotchas (node ids get a random suffix, so pass node objects; and beware the double budget).
- **Knowledge-base reranking** — new `rerank.*` defaults via `set_defaults` / `get_defaults`, with the 128k-token candidate budget. Note it is **index-wide shared state** with no per-search override, and that `score` changes meaning once reranking is on. Reachable only through the untyped `index.run(action=…)` pass-through — there is no typed SDK surface.
- `aix.SplittingOptions` (`WORD` / `SENTENCE` / `PASSAGE` / `PAGE` / `LINE`) supersedes bare `split_by` strings.
- `Tool(code=…)` now accepts a **callable**, not just a string — the migration path off the removed `aix.Utility`.
- `File.delete()` and `File.get_signed_url()`; `Metric.get_many()` / `Skill.get_many()`; the APIKey limit setters and `APIKey.list()`.
- `output_format` and `context_overflow_strategy` are now typed `Literal`s, so valid values are discoverable rather than guesswork.

### Removed / breaking in 0.3.0
- **`aix.Utility` is gone.** Wrap Python functions with `aix.Tool` instead.
- **`aix.Resource` is deprecated** in favour of `aix.File` (`Resource is File` is `True`, and it emits a `DeprecationWarning`).
- **`File.url` no longer exists** → `get_signed_url()`. `File.create_from_file()`, the `file_path=` alias and `relative_path` are gone, and `File.__init__` no longer takes `is_temp` — though `FileUploader.upload(..., is_temp=True)` still does, so the upload recipe is unchanged.
- **v1 is removed.** `0.2.48` was the last release shipping it; `aixplain.factories` imports now raise `ModuleNotFoundError`.

### Fixed — things this skill had wrong
- Attached files appear as a read-only **`agent_files/`** folder, not `reference_files/`.
- The claim that MCP tools **cannot** be deleted from the SDK was overstated. `Tool` overrides none of `delete` / `before_delete` / `build_delete_payload`, the path is identical in 0.2.48 and 0.3.0, and `"Asset is not a utility"` appears nowhere in the SDK — so it is backend-side and version-dependent. Now scoped accordingly, with the REST call kept as a fallback.
- **The deployment taxonomy was materially wrong.** Dedicated is an option of the **managed cloud**, not of Private; private containers run on **CPUs** (GPU nodes only to host your own models); and the assertion that aiXplain staff have **no** access was incorrect — staff reach the environment only when you grant it, for install, update and patch.
- `aixplain.v2.exceptions.TimeoutError` **does** subclass the builtin, so a plain `except TimeoutError:` catches it (the docs say otherwise). The old `execution_params={"max_time": 900}` double-workaround is **obsolete** on 0.3.0 — the SDK no longer sends a `maxTime: 300` default.
- The Marketplace Search MCP endpoint is `models-mcp.aixplain.com`; older unlisted copies point at the DEV host, which will not serve a PROD key.
- Marketplace search is keyword-based: **sentence-style queries return nothing** (`speech to text model that supports arabic` → 0 results; `speech to text arabic` → 10). Use 2-4 keywords.

### Known and unresolved
- **`aix.EvolveType`** (`MAJOR` / `MINOR` / `PATCH`) is exported but **inert** — it appears only in its own definition and re-exports; nothing consumes it. `evolve=` *is* a real run kwarg (declared on the `AgentRunParams` TypedDict, hence absent from `run()`'s visible signature) typed as a bare `str`, but the backend's schema is unverifiable from here. Don't build code around the enum.
- **`Budget.max_cost` enforcement is contested**: our field test found it accepted, persisted and ignored; the 0.3.0 docs show it blocking with `BLOCKED_BY_BUDGET`. Nothing in the SDK settles it. Bound runs with `max_duration_seconds` / `max_iterations` until retested.
- **`Metric.create()` still scores an empty string** (`give_metric_input()` returns `''` because every branch sits behind a flag defaulting to `False`) — re-confirmed unfixed on 0.3.0. Reported upstream as aiXplain#1170.

### Tooling — two silent failures fixed in the refresh pipeline
Both were "a check that cannot fail", and both had been quietly degrading earlier reports:
- **The documentation diff was not running.** The docs repo rewrote its history, pruning the recorded baseline commit. `docs_diff` treated that as a shallow clone and fell back to listing *every* tracked file with status `?` — which the summary then reported as "204 doc changes". The real figure was 57. A missing baseline is now resolved by date and announced loudly, or reported as `UNKNOWN`; it can no longer masquerade as a result.
- **`snapshot-sdk` was baselining the wrong SDK.** The re-exec into the repo venv listed `snapshot-sdk` among its modes, but the mode returned *before* reaching it, so the baseline was written from the installed PyPI wheel. It would have recorded 0.2.48 while the skill targeted 0.3.0. The mode now runs after the re-exec and prints which interpreter it snapshotted.

---

## 2026-10-29 — Tracing, and the docs restructure
**SDK 0.2.48** (unchanged) · **docs [`04d8c08`](https://github.com/aixplain/sdk-documentation/commit/04d8c08)** · 54 doc changes, 0 API drift

Upstream split the agents documentation into focused pages (`budgets`, `files`, `sessions`, `skills`, `triggers`, `tracing`) and consolidated others (`databases` replaces `sqlite` + `postgresql`; `team-agents` and `shared-memory` were removed and folded elsewhere).

### Added
- **`references/tracing.md`** — new reference: reading `response.data.steps`, execution metrics, tracing subagents in a team, watching a run live (`progress_format` / `progress_verbosity` / `AgentProgressTracker`), and the dashboard.
- Budgets: the full `governance` triple (`ALLOWED` / `BLOCKED_BY_BUDGET` / `BLOCKED_BY_INSPECTOR`) and per-run budget overrides.
- Files: the `reference_files/` runtime surface, plus the three known limits (no `File.delete()`, `url` can be `None`, a file id is not a run input).
- Sessions: `Session.get`, server-side resume, `SessionMessage` fields, `history` vs `session`.
- Skills/Triggers: constructor overrides of `SKILL.md` frontmatter; `interval` / `timezone` semantics.
- SQL: rewritten from `databases.md` — PostgreSQL has **no `commit`** (writes go through `query`) and is **not yet supported inside agents**.
- Usage examples for previously example-free sections (marketplace search, Web Search, Marketplace Search, Code Execution, the travel/multi-source pattern, REST upload, v1→v2 migration, inspector validation, dashboard lookup).

### Fixed — v1 is gone sooner than this skill said
- **v1 is removed in SDK `0.3.0`**; `0.2.48` is the last release that ships it. The skill previously quoted a 2027-02-01 sunset and handed out `aixplain.factories` snippets for pipelines / fine-tuning / benchmarking — that code cannot run on 0.3.0+. Those sections now route to Studio or a team agent instead, and the migration guide shows the v1 call shapes without un-runnable imports.
- The refresh pipeline now enforces the same rule the aiXplain repo enforces in CI: shipped markdown may not import a removed v1 path.

### Fixed — three things this skill had wrong
- **An `abort` inspector does not null the output.** The run still returns `SUCCESS` and `data.output` holds the inspector's **critique**; the block is reported in `data.governance["status"]`. Check governance, not `output`.
- **Agents do expose an MCP endpoint** (`/agent/mcp/<id>`) — the previous "agents have no MCP server" note was wrong.
- **`inputs.reset()` restores the cached default**, it does not unset to `None`.

### Changed
- Tavily's canonical path is now `tavily/tavily-web-search/tavily`; the old `tavily/tavily-search-api` is **Legacy** — kept only as a "don't use" marker.
- Asset references moved to canonical three-segment paths throughout.
- Tooling: `publish` now defaults to the **`development`** branch (this repo's convention); `DOC_TO_REF` learned the new documentation paths.

---

## 2026-10-08 — Documentation catch-up; Arabic retired
**SDK 0.2.48** (unchanged) · **docs [`6d7ec31`](https://github.com/aixplain/sdk-documentation/commit/6d7ec31)** · 40 doc changes, 0 API drift

### Added
- **Files** on agents: a local folder uploads as one asset with its full tree; a public URL is streamed to the platform on `save()`.
- **RLM (Recursive Language Model)** in `models.md` — long-context analysis via an orchestrator/worker REPL sandbox.
- `references/evaluation.md` rewritten against the now-published `eval_experiment` / `agent_evaluator` / `eval_results_display` pages: real `Experiment` / `EvalCase` / `Dataset` / quality-gate workflow.

### Removed
- **Arabic (`.ar.md`) translations** — no longer maintained. Translation support was also removed from the refresh pipeline, so the validator now checks every shipped file.

### Reported upstream
- `sdk-documentation#271` (filed in the previous release) was **closed** — all three breaking doc bugs fixed.
- Filed `aiXplain#1170`: `Metric.create()` metrics score an **empty string** (`agent_response_data_fields` defaults to all-`False`, `create()` never sets it, so `measure()` posts `{"data": ""}`).
- Filed `sdk-documentation#288`: stale `reset_input()` example, `rlm.md` missing the `rag` mode, and `num_results` vs `top_k`. All three have since been fixed upstream.

---

## 2026-09-11 — SDK 0.2.48: breaking changes
**SDK 0.2.44 → 0.2.48** · **docs [`f5c016a`](https://github.com/aixplain/sdk-documentation/commit/f5c016a)** · 37 doc changes, 18 API diffs, 3 broken snippets

### Fixed — code that no longer runs
- **Inspectors redesigned.** The `aixplain.v2.inspector` config classes (`InspectorAction`, `EvaluatorConfig`, `EditorConfig`, …) were **removed from v2**. Guardrails are now plain strings and dicts: `aix.Inspector(action="abort", metric={"assetId": …, "prompt": …})`. Retries go **inside** the action dict — `action={"type":"rerun","max_retries":2,"on_exhaust":"abort"}`; top-level kwargs raise `TypeError`.
- `FileUploader` moved out of `aixplain.v2.file` (now `from aixplain.v2 import FileUploader`).
- `model.inputs` helpers renamed: `.required`, `dict(items())`, `.reset(k)`, `.reset()`.

### Fixed — two **silent** failures (no error raised)
- `agent.max_iterations = N` after construction never reaches the payload — set `agent.budget.max_iterations`.
- `generate_session_id()` / `create_session()` were removed and `session_id=` is **silently stripped** from a run, giving a stateless run with no warning. Use `aix.Session`.

### Added
- Sessions, Skills, Triggers, `Budget`, `aix.File`, pre-built marketplace guardrails (`aix.Inspector.get/search`), `response.data.governance`, Desktop deployment, MCP marketplace access.
- Field-verified runtime gotchas promoted into `SKILL.md` so they are always in context: `agent.save()` resets `agent.llm`; `Budget(max_cost=)` is persisted but only checked **between steps**; aiR index search honours `num_results` (`top_k` is ignored); `model.as_tool()` breaks video input.

---

## 2026-06-29 — Initial release
**SDK 0.2.44** · **docs [`dc57609`](https://github.com/aixplain/sdk-documentation/commit/dc57609)**

First version: a `SKILL.md` router plus per-domain references covering models, agents and team agents, tools and integrations, knowledge bases / RAG and memory, runtime governance, deployment and the access APIs, and a pattern cookbook. Validated against the live platform with a with-skill vs. baseline benchmark across transcription, RAG, web research and a governed team.
