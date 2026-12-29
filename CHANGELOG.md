# Changelog

## Unreleased

### Changed: bash needs a team grant, and the refusal is clear

The platform now allows bash per team, not per agent. A save that adds `bash` to
`builtin_tools`, for a team without the bash grant, fails with HTTP 403 and the code
`err.agent_bash_team_not_granted`. `agent.save()` and `agent.duplicate()` now raise a
`ResourceError` that names the agent, says how to get the grant, and keeps
`status_code` 403 and `response_data`. Before, the error showed only the code. An agent
that already has bash still saves. Its runs skip bash, with a warning, until its team
gets the grant.

### Added: `run_async(session=...)`

`agent.run_async(query, session=...)` posts the message to the session and returns at
once, with `url`, `session_id` and `request_id` on the result. It used to raise
`NotImplementedError`. Wait for the answer with `agent.sync_poll(result.url)`. The rules
of `run(session=...)` apply. The poll does not know the session's budget, so pass
`timeout=` to it when the session allows long runs.

### Fixed: large uploads failing after 10 seconds on slow connections

The S3 PUT behind `FileUploader`, agent attachments and `File.save()` was held to the
10-second connect timeout for the whole body, regardless of the 300-second read
timeout: urllib3 keeps the socket at the connect timeout while it sends the request,
and the file was sent as one block. Uploads now stream the file and use an upload
timeout of at least 120 seconds per block (`AIXPLAIN_HTTP_UPLOAD_TIMEOUT`), so only a
stalled transfer times out. An empty file is sent as an empty body with
`Content-Length: 0`, since a streamed empty file would go out chunked, which a
presigned S3 PUT rejects. A client timeout in any shape `requests` accepts still works for
uploads: a pair with a `None` slot keeps it, and a `urllib3` `Timeout` or other shape is
passed through unchanged. `nan`, `inf` and other non-finite values of the
`AIXPLAIN_HTTP_*_TIMEOUT` variables are ignored with a warning, like non-numeric ones.

### Changed: the Debugger's default agent id, an override, and a clearer error

`aix.Debugger()` and `result.debug()` looked up agent `696fdccad63e898317c097a0`,
which does not exist on the test or production backends and points at a retired
tool on dev. The default is now `6a83989b20d5ce8082cdc775` (aiXplain Debugger Agent
c3), which exists on dev only: until a debugger is deployed on production (ENG-3651),
`result.debug()` still fails there unless `AIXPLAIN_DEBUGGER_AGENT_ID` names one.
That variable overrides the default for a backend that deploys the debugger under
another id. A missing debugger agent now raises a `ResourceError` naming the id, the
backend and that variable; it used to raise `APIError: Not Found`, so code catching
`APIError` there must catch `ResourceError` instead.

### Added: per-tool `timeout` for agent tool calls

Set `timeout` (seconds) on a `Model`, `Tool` or `Integration` before attaching it
to an agent to cap how long the agent waits for each call to that tool:

```python
tool = aix.Tool.get("...")
tool.timeout = 30
agent = aix.Agent(name="my-agent", tools=[tool])
agent.save()
```

It is sent on the agent's tool entry when the agent is saved; unset, the
platform's default for that tool applies. The value takes effect only where the
platform stores it (ENG-3903) and the agent engine applies it (ENG-3817). On a
platform that does not store it, saving the agent (create or update) warns.

- Any real number of seconds is accepted (`int`, `float`, `Fraction`, `Decimal`).
  A value that is not a positive, finite number raises `ValidationError` from
  `agent.save()` (not the `ResourceError` other save failures raise), whether it
  is set on a tool object or in a plain tool dict, on a plain `Agent(...)` or on
  `client.Agent(...)`. A value above 3600 seconds warns: the agent runtime cuts
  it down to its run ceiling (3600 seconds by default).
- Changing it on a saved agent marks the agent modified, so it takes effect only
  after `agent.save()`; unlike input values there is no per-run override.
- Setting it back to `None` on a tool the platform stored a timeout for clears
  it on the next save, as does a tool dict with `"timeout": None`. A tool entry
  that leaves the key out (a plain dict or a tool id) keeps the stored value.
  What counts as stored is read from the save response, not assumed.
- A `timeout` key in a model or tool record returned by the backend is ignored, so
  a platform default is never saved back as the user's override. In an agent
  record, an invalid stored value is dropped with a warning instead of making the
  next save fail.
- It is a different setting from `run(timeout=...)`, which bounds how long a direct
  call waits for its result, and from `RLM.timeout`; both are unchanged.

### Added: speed settings on an agent

- `aix.Agent` has `effort_policy`, `thinking_deadline_seconds`,
  `after_tool_thinking_deadline_seconds`, `tool_result_max_chars`,
  `tool_result_max_chars_by_tool`, `tool_overrides`, `tool_result_trim` and
  `skill_judge`. They are saved with the agent, loaded back, duplicated, and used
  by every later run. A setting left unset is not sent.
- Each takes a dataclass (`EffortPolicy`, `EffortRouter`, `ToolOverride`,
  `ToolResultTrim`, `SkillJudge`) or a plain dict in snake_case or camelCase. An
  unknown key raises a `ValidationError` (a `ValueError`) that names it. Tool names
  used as keys are sent as written.
- A run uses the settings saved on the platform, not the values the local object
  holds, so save before you run. One run, or a session, can override each but
  `skill_judge` through `execution_params`, and sends only what it passes there. `effort_policy=False`, `tool_result_trim=False` and a deadline
  of `0` turn a saved setting off for that run.
- The two thinking deadlines act on `agent.run()` and on streamed runs. A call
  dropped at a deadline is still billed by the provider but is not in the run's usage.
- Needs a backend and an agent engine with these settings. An agent loaded from an
  older backend has them all as `None`.

### Fixed: model inputs `top_p`, `top_k` and `max_tokens` on an agent's model

- Set through a `Model` (`llm.inputs.top_p = 0.9`), these three were sent as `topP`,
  `topK` and `maxTokens`, names the agent engine does not read, so they had no
  effect. A value that differs from the model's catalog default is now sent in
  snake_case. A value equal to the catalog default, set explicitly or restored by
  `reset()`, is sent as before and still has no effect, so an agent you did not
  touch runs the same.
- **Behaviour change.** A `top_p` or `top_k` set on an agent's model earlier, which
  had no effect, now applies: on the next run of that object, which sends its
  model's inputs, and on every run once the agent is saved again. The agent's
  answers can change. Some providers refuse `temperature` and `top_p` together: a save or run
  that used to work can then fail. Check the model's inputs before you save an
  agent that has them.
- `llm.inputs.max_tokens` still has no effect on `agent.run()`, which sends the
  agent's own limit: set `agent.max_tokens` instead.

### Security: key handling, attachments, skill downloads and telemetry (BUG-948)

- `Aixplain(api_key=...)` no longer writes the key into `os.environ`
  (`TEAM_API_KEY` / `AIXPLAIN_API_KEY`). Child processes no longer inherit it,
  and a later `Aixplain()` with no key no longer silently reuses it. Code that
  read `os.environ["TEAM_API_KEY"]` after constructing a client, or called
  `upload_file()` / `parse_code()` without `api_key=`, must now pass the key
  explicitly (for example `api_key=aix.api_key`). Likewise the lazily built
  `aixplain.aixplain_v2` client reads only the environment, not a key passed to
  an earlier `Aixplain(api_key=...)`. The standalone upload helpers
  now also fall back to `AIXPLAIN_API_KEY`.
- Passing a local file as a plain string in `attachments` is deprecated: it
  still uploads but emits a `FutureWarning`. Pass `pathlib.Path(...)` or
  `{"path": ...}` instead. A plain string naming a dotfile or a system path
  (`/etc`, `/proc`, `/sys`, `/dev`, or the `/run/secrets` and `/var/run/secrets`
  container mounts; the system-path list applies on POSIX only) is refused before
  anything is read, as is a symlink that resolves into a dot-directory under the
  home directory, and
  `AIXPLAIN_STRICT_ATTACHMENTS=1` rejects every plain-string local path now.
  URL detection (`http://`, `https://`, `s3://`) is case-insensitive.
- `Skill.download()` reduces the backend-supplied skill name to a bare file
  name, so the default `./{name}.zip` path cannot escape the current directory.
- Set `AIXPLAIN_NO_TELEMETRY=1` (or `AIXPLAIN_DISABLE_GEOLOCATION=1`) to skip the
  `ipinfo.io` lookup behind agent-run metadata; see `docs/run-metadata.md`.
- Added `SECURITY.md`; the package classifier is now `Development Status :: 4 - Beta`.

### Changed: security hardening (BUG-1452)

- Passing `api_key=` to an individual call (`get`, `search`, `delete`, `run`,
  `run_async`, `run_stream`) now emits a `DeprecationWarning`. The value was
  already ignored; authenticate with `Aixplain(api_key=...)` instead. The
  per-call parameter will be removed in the next major version.
- Folder uploads (`Skill.save` / `Skill.update` on a folder, `File.save` on a
  directory) skip hidden files and folders (`.env`, `.git/`, ...),
  `__pycache__/`, `node_modules/` and symlinks that leave the folder. Pass
  `include=[...]` (relative paths or `fnmatch` patterns) to upload hidden paths
  deliberately.
- `File.save()` from a URL uses the 30 s fetch timeout and refuses bodies over
  `File.MAX_URL_SOURCE_BYTES` (1 GiB) without writing past the cap; folder
  downloads refuse archives over `File.MAX_ARCHIVE_BYTES` (10 GiB uncompressed)
  or `File.MAX_ARCHIVE_ENTRIES` (100,000 entries). RLM URL contexts are capped
  at 50 MiB.
- `AIXPLAIN_ALLOW_PRIVATE_FETCH=1` no longer reopens any link-local
  (`169.254.0.0/16`), `fd00:ec2::/32` or `100.100.100.200` address, including
  their IPv4-mapped, 6to4 and NAT64 forms.
- Presigned uploads to `amazonaws.com` are accepted only for S3 hosts. Set
  `AIXPLAIN_UPLOAD_S3_BUCKETS` to pin them to specific buckets; add any other
  host through `AIXPLAIN_UPLOAD_HOST_ALLOWLIST`.

### Changed: tighter URL and context handling (BUG-1451)

- A `.env` in the working directory can no longer set `BACKEND_URL`,
  `*_RUN_URL`, `AIXPLAIN_TRUSTED_HOSTS`, `AIXPLAIN_ALLOW_PRIVATE_FETCH`,
  `AIXPLAIN_UPLOAD_HOST_ALLOWLIST`, `AIXPLAIN_ALLOW_INSECURE_URLS`,
  `SENTRY_DSN`, `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`,
  `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `SSL_CERT_FILE` or `SSL_CERT_DIR`.
  They are ignored with a warning; export them in the shell or CI instead. An
  https `*.aixplain.com` value for `BACKEND_URL` / `*_RUN_URL` is still loaded.
- `upload_file()` and `FileUploader` now apply the same URL policy as
  `Aixplain()`: a plain `http://` backend (including `http://localhost`) is
  refused unless `AIXPLAIN_ALLOW_INSECURE_URLS=1` is exported.
- URLs whose host is malformed (for example containing `\`, whitespace or
  control characters) are refused by the URL policy and the trusted-origin
  check.
- `validate_fetch_url` now refuses every non-global address, including
  100.64.0.0/10, unless `AIXPLAIN_ALLOW_PRIVATE_FETCH=1` is set; cloud metadata
  addresses stay refused either way.
- `RLM.run(data=str)` no longer reads a file when the string names one; a `str`
  is always text (or a URL). Pass `pathlib.Path(...)` or `context_path=` to load
  a file. A `FutureWarning` is emitted once when a `str` names an existing file.
  Parallel and rag results are now redacted like recursive results.

### Changed: `Eval` sends the case reference to metrics

`Eval` now calls `metric.measure(agent_response, reference=case.reference)`.
`Metric.measure` adds a `Reference: <value>` line to the metric's `data` string
whenever the case reference is not `None` or a blank string. The line is added
regardless of the `query` / `trace` / `output` flags, so existing metrics used
with cases that have a reference (including reference-free rubrics) now see it.
To keep the old payload, leave `EvalCase.reference` unset. A custom `measure()`
override without a `reference` keyword still runs, without the reference, and
raises a one-time `UserWarning`.

### Fixed: RLM final answers with parentheses, and the forced final answer

`FINAL(...)` is parsed with balanced parentheses, so `FINAL(f(x) returns 2.)`
keeps its full text. When the loop hits `max_iterations` or `timeout`, the
forced reply is now parsed and a `FINAL_VAR(name)` reply is resolved from the
REPL. An unparseable, empty or unresolvable forced reply returns
`status="FAILED"` with the raw reply in `data`, and
`RLMResult.final_answer_forced` marks every forced answer.

### Fixed: v2 search filters, `Page.page_total` and polled model details

- `Model.search` sends `Function` members as the backend's kebab codes
  (`text-generation`) and accepts `function=` as an alias of `functions=`.
  (`Tool`/`Integration.search` encode `functions` the same way, but their
  endpoints do not filter by it yet.) Filters `v2/models/paginate` does not read
  (`source_languages`, `target_languages`, `is_finetunable`, `ownership`,
  `status`) are no longer sent and emit a `FutureWarning`; undeclared keywords
  raise `ValidationError`. `sortBy`/`sortOrder` are no longer sent next to `sort`.
- `Agent.search` sends `sort: [{field, dir}]` and forwards `status` as a single
  `draft`/`onboarded` value (a one-element list is unwrapped); other statuses,
  several statuses, and `ownership` are not accepted by the backend, so they
  warn and are not sent. Undeclared keywords
  raise `ValidationError`.
- `Page.page_total` is now the number of pages (backend `pagesCount`, or
  `ceil(total / page_size)`), as documented. It used to hold the number of items
  on the page; use `len(page.results)` for that.
- A polled model run keeps `details` (reasoning, tool calls, finish reason),
  matching the synchronous path.

### Added: typed v2 Index API (`aix.Index`)

`aix.Index` is the v2 replacement for v1 `IndexFactory` / `IndexModel` (BUG-1455,
porting the ENG-3148 work that was never merged). It covers the control plane
(`create`, `list`, `get`, `delete`) and the data plane (`upsert`, `search`,
`count`, `get_record`, `delete_record`, `retrieve_records_with_filter`,
`delete_records_by_date`). The supporting types import from the package root:
`Record`, `IndexFilter`, `IndexFilterOperator`, `Splitter`, `IndexResult`,
`AirParams`, `VectaraParams`, `GraphRAGParams`, `ZeroEntropyParams`, and the
`EmbeddingModel` and `IndexStores` enums (also available on the client as
`aix.EmbeddingModel` / `aix.IndexStores`). `Splitter.split_by` accepts the plain
string form (`"sentence"`). Local files passed to `upsert` or `search` are
uploaded with the client's own API key. See
[`IndexFactory` → `aix.Index`](MIGRATION.md#indexfactory--aixindex).

### Fixed: uploads to path-style S3 URLs used the wrong bucket

`S3Uploader.construct_s3_url` recognised only virtual-hosted S3 URLs
(`https://<bucket>.s3.amazonaws.com/...`). For path-style and regional URLs it
fell back to the hard-coded `aixplain-uploads` bucket, so the returned
`s3://` link pointed at the wrong bucket. It now reads the bucket from both URL
styles, including regional hosts.

### Added: SDK type information

The package now ships `py.typed`. Type checkers such as mypy will check SDK
usage against its annotations. Downstream projects using `ignore_missing_imports`
for `aixplain.*` may see new diagnostics after upgrading; review those diagnostics
when updating the SDK.

### Fixed: unrestricted API key limits

Unset API key rate-limit dimensions now save as `-1` (unrestricted); explicit
`0` still blocks requests. Existing keys saved with unintended zeros are not
automatically repaired: fetch each affected key, set only the dimensions that
should be unrestricted to `None` in `global_limits` and `asset_limits`, then
call `save()`. Re-saving without resetting those zeros preserves them because
the SDK cannot distinguish intentional blocking from an old unset value.

Backend unrestricted rate and usage limits decode to `None`. User-supplied
limits must be non-negative integers or `None`, including when using wire-name
aliases such as `tpm`. Plain `Dict[str, Any]` limit variables remain accepted
alongside `APIKeyLimitsDict` and `APIKeyLimits`.

### Removed: Python 3.9 support

`requires-python` is now `>=3.10, <4`, and CI runs on 3.10. Python 3.9 reached
end of life in October 2025 and GitHub's `ubuntu-latest` runner no longer ships
a 3.9 build. On Python 3.9, pip keeps resolving the last release that supported
it.

### Added: structured warnings on agent runs, and on a failed run's exception

`AgentRunResult.warnings` and `AgentResponseData.warnings` list the run's
non-fatal issues as `AgentWarning(code, message)`. They can be present on a
`SUCCESS` run; a warning never means the run failed.

A `FAILED` agent run now raises `AgentRunFailedError`, a subclass of `APIError`
(so existing `except APIError` handlers still catch it), with
`error_details` (`AgentError(code, message)`, the single fatal error) and
`warnings` attached instead of only a message string.

`diagnostic_error_codes` is deprecated: it mixes fatal and non-fatal codes.
Use `error.code` and `warnings[].code` instead.

### Fixed: `agent.budget.max_duration_seconds` was ignored on every run

`agent.run()` always sent `executionParams.maxTime: 300`, and the backend ranks
`maxTime` above `budget.maxDurationSeconds`, so the agent's, the session's and
the run's duration cap were all replaced by 300 seconds. The SDK no longer sends
a `maxTime` default; the backend resolves the cap from the budget and falls back
to its own default (600 seconds). An explicit `execution_params={"max_time": ...}`
is still sent unchanged.

### Added: versionless imports for the whole public surface

`from aixplain import X` now works for every public name. `aixplain/__init__.py`
already star-re-exports `aixplain.v2.__all__`; the commonly used classes that had
been left out of that list were added:

- `Model`, `Integration`, `ModelResult`, `ModelResponseStreamer`, `Usage`,
  `StreamChunk`, `Message`, `Parameter`, `Pricing`, `VendorInfo`, `Version`,
  `PromptTokensDetails`, `CompletionTokensDetails`, `Detail`
- `AgentRunResult`, `AgentResponseData`, `RoleModelRef`, `ToolResult`
- `ActionSpec`, `ActionInputSpec`, `IntegrationResult`, `ToolId`
- `Result`, `DeleteResult`, `Node`
- `ToolDict`, `ParameterInput`, `ParameterDefinition`, `APIKeyLimitsInput`
- `AUTO_DEFAULT_MODEL_ID`

The versioned path (`from aixplain.v2.<module> import X`) keeps working
unchanged; this is a non-breaking addition.

### Added: `from_row` on every gettable resource

`aix.Model.from_row(row)` (and `aix.Tool`, `aix.Agent`, `aix.Integration`, ...)
builds a resource from a raw backend row you already hold, exactly as `get`
would, without a request: it lifts `assetInfo` into `path`, deserializes,
binds the client and marks the instance saved. It replaces importing the
private `aixplain.v2.resource._flatten_asset_info` and calling `from_dict`
by hand.

### Changed (breaking): `aixplain.exceptions` now aliases the v2 hierarchy

`aixplain.exceptions.ValidationError` / `ResourceError` were v1-era classes that
nothing in `aixplain.v2` raised, so `from aixplain.exceptions import ValidationError`
silently caught nothing. They now resolve to the same objects as
`aixplain.ValidationError` / `aixplain.ResourceError` -- the classes the SDK
actually raises. `aixplain.exceptions` now exports only the v2 classes
(`AixplainV2Error`, `APIError`, `AixplainIssueError`, `ValidationError`,
`ResourceError`, `TimeoutError`, `FileUploadError`, `UntrustedURLError`).

What changes for code that used the old classes through `aixplain.exceptions`:

- The constructor is the v2 one, `(message, details=None)`. Passing v1 keywords
  such as `status_code=` raises `TypeError`, and the v1 attributes
  (`status_code`, `error_code`, `category`, ...) are gone.

### Deprecated: v1 names in `aixplain.exceptions`

`AixplainBaseException`, `AuthenticationError`, `AlreadyDeployedError`,
`BillingError`, `SupplierError`, `NetworkError`, `ServiceError`, `InternalError`
and `get_error_from_status_code` still import from `aixplain.exceptions`, but now
emit a `DeprecationWarning` and will be removed from it in 0.4.0. The SDK never
raises them, so `except AuthenticationError:` does not catch an API failure:
catch `aixplain.APIError` and check `status_code` instead (e.g. `401`). The
warning says so. The names stay importable from `aixplain.exceptions.types`.
They are no longer in `aixplain.exceptions.__all__`, so a star-import does not
pull them in.

The v1 `ValidationError` / `ResourceError` (what `get_error_from_status_code`
returns) now also subclass the v2 classes of the same name, so
`except aixplain.ValidationError` catches them, and `except AixplainBaseException`
still does too.

See [MIGRATION.md](MIGRATION.md#import-paths) for the old -> new mapping. A
follow-up in `aixplain-agents` switches its versioned imports to the root.

## 0.3.0

### Removed: SDK v1

SDK v1 — the legacy factory API — is gone. `aixplain/v1/` no longer ships, and the
`aixplain/_compat.py` redirects that made `aixplain.factories`, `aixplain.modules`,
`aixplain.enums`, `aixplain.decorators`, `aixplain.base` and `aixplain.processes`
resolve into it were removed with it. v2 is the only supported surface.

Importing a legacy path now raises a `ModuleNotFoundError` naming its v2
replacement, the release you can pin, and the guide — not a bare "No module named":

```text
'aixplain.factories' was part of aiXplain SDK v1, which was removed in 0.3.0.
Construct a client and use its resources:
    from aixplain import Aixplain
    aix = Aixplain()
  AgentFactory       -> aix.Agent
  ModelFactory       -> aix.Model
  ...
The last release that shipped v1 is 0.2.48; pin it with "pip install 'aiXplain==0.2.48'" if you need more time.
Migration guide: https://github.com/aixplain/aiXplain/blob/main/MIGRATION.md
```

**The last release that contained v1 is `0.2.48`.** It stays on PyPI and stays
installable; code pinned to it keeps running unchanged.

Seven v1 factories — `PipelineFactory`, `BenchmarkFactory`, `CorpusFactory`,
`DataFactory`, `DatasetFactory`, `FinetuneFactory`, `WalletFactory` — had no v2
equivalent and were removed without one. If you depend on any of them, stay on
`0.2.48` and [open an issue](https://github.com/aixplain/aiXplain/issues) naming
it. `IndexFactory` was listed here too until `aix.Index` shipped in the same
release (see "Added: typed v2 Index API" above).

`aixplain._compat.AixplainV1DeprecationWarning` is kept as an importable name,
although nothing emits it any more. `-W` options and `filterwarnings` entries
that name it (for example `error::aixplain._compat.AixplainV1DeprecationWarning`)
keep resolving instead of failing as an unknown warning category. It still
subclasses `DeprecationWarning`.

### Removed: `aix.Utility`

Custom Python code is a `Tool` in v2, not a separate resource. `aix.Tool(code=...)`
now accepts a function as well as a source string, so what `aix.Utility` was used
for moves across unchanged:

```python
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b

tool = aix.Tool(name="add", description="Add two numbers", code=add)
```

`ScriptFactory`, `AgentFactory.create_custom_python_code_tool` and
`ModelFactory.create_utility_model` all map to `aix.Tool`. One capability does not
come across: a v1 utility model was a standalone asset that appeared in model
search and ran on its own, whereas a tool belongs to an agent. Onboarding a
standalone utility-model asset has no v2 equivalent.

`UtilityModelInput` and `UtilityModelInputDict` are still exported, but nothing in
the SDK consumes them now that the resource is gone; whether they stay is tracked
in ENG-3720.

Also removed, because they existed only to serve v1:

- The `aixplain` console script (`aixplain list`, `aixplain onboard`, …), which
  wrapped the v1 model-onboarding factory. Use the web console.
- `aixplain.utils.file_utils`, `request_utils`, `asset_cache`, `cache_utils`,
  `llm_utils`, `evolve_utils`, `validation_utils` and `convert_datatype_utils`.
  `url_safety` and `user_info_utils` stay.
- `aixplain.utils.config`. Nothing in the package imported it any more, so its
  checks never ran. The environment variables only it read -- `SENTRY_DSN`,
  `MODEL_API_KEY`, `HF_TOKEN` and `PIPELINE_API_KEY` -- are no longer read, and
  the SDK does not initialise Sentry. Configure the SDK through
  `Aixplain(api_key=..., backend_url=...)` or the environment variables
  `Aixplain()` reads. When `TEAM_API_KEY` and `AIXPLAIN_API_KEY` are both set
  and differ, `Aixplain()` now emits a `UserWarning` and uses `TEAM_API_KEY`
  (the old module raised, but only if something imported it).
- `aixplain/v2/enums_include.py`, a re-export shim over the v1 enums that nothing
  imported, and the `generate.py` code generator that rendered it.

See [MIGRATION.md](MIGRATION.md) for the factory-by-factory map.

### Added: API key limits as plain data

`asset_limits` and `global_limits` take dicts on the user-facing field names, so
configuring a key no longer depends on the SDK's module layout:

```python
key = aix.APIKey.get("Production")     # a key ID, a key value, or a name
key.asset_limits = [{"model": "openai/gpt-5", "token_per_minute": 10_000, "token_type": "output"}]
key.save()
```

The dict is typed as `APIKeyLimitsDict`, so a misspelled field is a type error;
at runtime an unknown key raises and names the accepted fields, rather than
being dropped (which used to mean "no limit"). `token_type` takes `"input"`,
`"output"` or `"total"` as well as `TokenType`. Reading limits back still gives
`APIKeyLimits` objects.

`APIKeyLimits` and `TokenType` remain the internal representation, behave exactly
as before, and now import from the package root:
`from aixplain import APIKeyLimits, TokenType`.

Two correctness fixes ride along:

- **An unset limit is distinguishable from a zero — in memory.** Every dimension
  defaults to `None` rather than `0`, `validate()` skips an unset one, and
  `to_dict()` leaves it out. *On the wire nothing has changed yet:* the backend
  rejects a partial limits payload with a 500, so all four dimensions are still
  sent, with `0` standing in for one you never set. Sending only the dimensions
  you set needs a backend change first and is tracked as follow-up work.
- **Key values are matched in full.** `get_by_access_key()` compared only the
  first and last four characters, so two keys sharing both resolved to whichever
  the backend listed first, and limits were written to a key the caller never
  named. Both it and `get()` now compare the whole value; if the backend returns
  masked keys and more than one is consistent with the value, they raise instead
  of guessing.

`APIKey.get()` resolves a key ID, a key value or a name — v1's `APIKeyFactory.get`
took a key value and v2's inherited `get` took an ID, so a renamed call used to
fail with "not found". An argument matching none of the three now says so.

### Added: plain data in place of imports, across v2

Every v2 enum and non-resource dataclass was audited and classified as **input**,
**output** or **internal**; the classification is recorded in
[docs/v2-plain-data.md](docs/v2-plain-data.md) so the next person does not repeat
it. Input types now accept plain data; output and internal types are unchanged
and still return objects.

Config structs take a dict on their user-facing field names, typed as a
`TypedDict`, with an unknown key raising an error naming the accepted fields:

```python
session = aix.Session(
    agent=agent,
    execution_config={"execution_params": {"output_format": "json"}, "criteria": "be terse"},
)
agent.budget = {"max_cost": 0.5, "max_iterations": 10}
agent.tasks = [{"name": "collect", "instructions": "...", "expected_output": "..."}]
trigger.configuration = {"type": "recurring", "time": "09:00", "repeat": {"every": 2, "unit": "hour"}}
```

covering `ExecutionConfig`, `Budget`, `Task`, `TriggerConfiguration`,
`TriggerRepeatRule` and `UtilityModelInput` (plus `APIKeyLimits`, above).

Input enums accept their string values — `agent.context_overflow_strategy =
"summarize"` — and each has a `Literal` alias (`ContextOverflowStrategyValue`,
`PrivacyValue`, `SupplierValue`, …) so a type checker accepts the string and
rejects a typo. These enums already subclassed `str`, so only the annotation was
missing.

**Everything importable is importable from `aixplain`, with no version segment.**
`aixplain/__init__.py` re-exports the whole `aixplain.v2` surface, so
`from aixplain import Budget, Privacy, ExecutionConfig` works. Existing imports
from `aixplain.v2` are unchanged, and so is every class and enum behind them.

Two fixes fall out of the audit:

- `Agent(tasks=[Task(...)])` raised `AttributeError` — the constructor assumed
  every task was a dict and called `Task.from_dict` on it.
- A misspelled key in a `budget` or `execution_config` dict was silently dropped,
  so `{"max_iteration": 10}` meant "no cap" rather than an error.

### Fixed: `expected_output` is always sent as JSON text

An agent's `expected_output` went over the wire in a different shape depending on
how it was sent. A run that passed a Pydantic class, an instance or a dict in
`execution_params` was refused with `400 executionParams.expectedOutput must be a
string`, a list was sent unencoded on direct runs, and `save()` stored a Pydantic
instance or a dict as an object, which the agent engine read back as a Python
repr rather than JSON. `save()`, `run()` and session runs now share one encoder:
a Pydantic class becomes its JSON schema, an instance its JSON, and any other
non-string value (a dict, list, tuple, number or bool) is JSON-encoded with
non-ASCII text left readable. Strings and `None` are sent unchanged, and a value
JSON cannot encode raises `ValidationError` instead of reaching the backend. Saving
a dict or Pydantic instance now changes what you read back; see the breaking
change below.

### Breaking, beyond the v1 removal

- **A dict or Pydantic-instance `expected_output` reads back as a JSON string.**
  It is now persisted as a string, the way a Pydantic class already was, so an
  agent fetched with `aix.Agent.get(...)` carries the string, and so does the
  agent you just called `save()` on, because a create re-reads the stored
  agent. `agent.expected_output["color"]` now raises `TypeError`;
  `json.loads(agent.expected_output)` gives you the object.
- **`APIKeyLimits` defaults changed from `0` to `None`.** This is a *read*-path
  break as well as a write one: `limits.token_per_minute > 0` now raises
  `TypeError` on an unset dimension. Compare against `None` first, or use
  `(limits.token_per_minute or 0)`.
- **`aixplain.TimeoutError` now also subclasses `builtins.TimeoutError`.** It is
  re-exported from the package root, so `from aixplain import *` rebinds the
  name; inheriting both means the name catches strictly more than before, never
  less. Code that distinguishes the two with `type(e) is TimeoutError` is
  unaffected; code relying on `issubclass(aixplain.TimeoutError, OSError)` being
  `False` is not.
- **Agent results carry a structured error** (PROD-2521). `AgentRunResult.error`
  and `AgentResponseData.error` are an `AgentError` (`code`, `message`) read from
  the run's `errorDetails`. Nothing existing changes: `error_message` is still
  filled with the run's error message (now taken from `errorDetails` when the
  service no longer sends the plain `error` string), `supplier_error` is
  unchanged, a failed run still raises `APIError` with the same message, and a
  failed step in `result.data.steps` still reads `"ERROR: <message>"` in its
  `output` (the raw response is left as sent). Steps also carry the new `error`
  (`{code, message}`) key.
