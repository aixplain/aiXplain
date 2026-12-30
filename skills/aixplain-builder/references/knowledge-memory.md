# Knowledge bases (RAG) & memory

## Knowledge base = an index tool on aiR

A knowledge base is a vector index created as a `Tool` bound to the aiR knowledge-base integration. There is no separate `Index` class — it's `aix.Tool(...)`. Workflow: **create → upsert documents → scope to read-only → attach to agent.**

### 1. Create

```python
import time
index = aix.Tool(
    name=f"Product Index {int(time.time())}",
    description="Vector database for product information.",
    integration="aixplain/air-knowledge-base/aixplain",   # or the asset id below
    # optional: pick the embedding model used at upsert time
    # config={"model": "67efd4f92a0a850afa045af7"},       # BGE-M3
)
index.save()
index.list_actions()    # eleven: search, query, count, upsert, get, list, delete,
                        #         metadata, split, get_defaults, set_defaults
```

> **Asset path vs hex id.** The docs now lead with the asset **path** `aixplain/air-knowledge-base/aixplain`. The hex id `6904bcf672a6e36b68bb72fb` is **unchanged and still current** (it is the integration's marketplace card, `https://app.aixplain.com/marketplace/integrations/6904bcf672a6e36b68bb72fb`). Both forms work: `Tool.integration` is typed `Union[Integration, str]` and the string is resolved with `Integration.get(...)`, which accepts either an id or a path. The embedding model `67efd4f92a0a850afa045af7` is unchanged too — the docs now name it **BGE-M3**.

Actions, and what each returns:

| Action | Returns |
|---|---|
| `upsert` | `{'status': 'success'}` — adds or replaces documents |
| `query` | list of records: **`id`**, `text`, `score`, `metadata` — the retrieval action to use |
| `search` | list of records: `text`, `score`, `metadata` — **no `id`** |
| `get` | the **list of chunks** for one document id |
| `delete` | removes a document id — i.e. **all** of its chunks |
| `count` | number of stored **chunks**, not documents |
| `metadata` | every metadata field and its stored distinct values |
| `set_defaults` | stores per-index search settings — currently **reranking** (see below) |
| `get_defaults` | the settings every search uses, and where each one came from |
| `list` | ⚠️ name only — not in the docs, not verified. Presumably enumerates stored documents/chunks. |
| `split` | ⚠️ name only — not in the docs, not verified. Presumably runs the chunker over text without storing it. |

> **⚠️ `search` vs `query` — pick `query` when you need record ids.** Both run the same semantic retrieval, but **`search` records carry only `text`, `score` and `metadata`**: `rec["id"]` raises `KeyError: 'id'`. `query` returns the identical records **with `id`** (PROD-verified 2026-12-29, e.g. `skua#chunk1` — the `#chunk` suffix is on `query` ids). This was the single most common crash in index code.
>
> The upstream docs **have now been fixed** (`bb0935d`, "Fixed the knowledge base search examples that read a removed id field"): the knowledge-base page no longer claims `search` returns `id`, and its examples read the document id out of chunk metadata instead. So if you must use `search`, recover the id this way — also PROD-consistent and now the documented route:
>
> ```python
> rec["metadata"]["splitter_metadata"]["source_id"]   # the document id, e.g. "prod3"
> rec["metadata"]["splitter_metadata"]["split_id"]    # chunk position in that document, from 0
> ```
>
> `query` is still the shorter path, and it is still **undocumented upstream** — the docs' action table does not list it.

> **Three of the eleven are unconfirmed.** `list_actions()` on a live index returns all eleven (field-verified). The docs now name eight (`upsert`, `search`, `get`, `delete`, `count`, `metadata`, `set_defaults`, `get_defaults`); `query` is PROD-verified but undocumented; `list` and `split` are names only. Before using `list` or `split`, read their real signatures off the asset: `index.list_inputs("list", "split")` prints each action's parameters and which are required. Don't guess the payload shape.

### 2. Ingest documents (`upsert`)

Records are dicts: `text` is the only required key. Add an `id` so you can update or delete the document later, and `metadata` to filter on it. (The retired page capped document text at 100,000 characters; the rewritten page drops that number and states the binding limit differently — see the chunk-size note below.)

```python
documents = [
    {"id": "doc1", "text": "Wireless headphones, $79, electronics", "metadata": {"category": "electronics", "price": 79}},
    {"id": "doc2", "text": "Cotton t-shirt, $19, apparel",          "metadata": {"category": "apparel", "price": 19}},
]
index.run(action="upsert", data={"records": documents})

# Override the default chunking (defaults are sentence / 10 / 3 — see the table):
index.run(action="upsert", data={
    "records": documents,
    "chunking": {"split_by": "sentence", "split_length": 3, "split_overlap": 1},
})

# Store each document as one record — no chunking at all:
index.run(action="upsert", data={"records": documents, "chunking": {"enabled": False}})

# Delimiter / regex splitting:
index.run(action="upsert", data={
    "records": documents,
    "chunking": {"split_by": "regex", "split_delimiter": r"\n#{1,3}\s",
                 "split_length": 1, "split_overlap": 0},
})
```

Omitting `chunking` entirely applies the defaults below — **not** the `3`/`1` shown above.

| `chunking.*` | Type | Default | Notes |
|---|---|---|---|
| `enabled` | `bool` | `true` | `false` = one record per document, no splitting |
| `split_by` | `str` or `aix.SplittingOptions` | `"sentence"` | `word` \| `sentence` \| `passage` \| `page` \| `line` \| `string` \| `regex` — there is **no** `"character"`. See the enum note below. |
| `split_length` | `int` | `10` | units per chunk, `>= 1` |
| `split_overlap` | `int` | `3` | `>= 0` **and** `< split_length` |
| `split_delimiter` | `str` | — | required when `split_by` is `"string"` or `"regex"` |

> **New in SDK 0.3.0: `aix.SplittingOptions`.** An enum for `split_by`, so you get an attribute instead of a bare string: `aix.SplittingOptions.SENTENCE`, `.WORD`, `.PASSAGE`, `.PAGE`, `.LINE` (verified by introspection — those **five** members, no others). It subclasses `str`, so `{"split_by": aix.SplittingOptions.SENTENCE}` serializes exactly like `"sentence"` and the plain-string form keeps working everywhere.
>
> Two caveats, both from the source: the enum **omits `"string"` and `"regex"`**, which the service still accepts and the docs still list — so delimiter/regex splitting has no enum member and must stay a string. And the enum is **decorative**: `SplittingOptions` appears only in `aixplain/v2/enums.py` and is referenced nowhere in `tool.py`, so nothing validates `split_by` on the way out. A typo in a bare string is still only caught server-side.

Two rules the rewritten page adds: when you pass `chunking` at all, pass **`split_by`, `split_length` and `split_overlap` together** rather than overriding one of them; and **each chunk must fit the embedding model's input limit** — 8,192 tokens for the default model. Overshooting it fails the upsert with `maximum context length is 8192 tokens`; lower `split_length`, or split by `"word"` for text with no sentence breaks.

Loading from CSV (metadata columns come back as strings — re-parse):

```python
import ast, pandas as pd
df = pd.read_csv("documents.csv")
df["metadata"] = df["metadata"].apply(ast.literal_eval)
documents = df.to_dict(orient="records")
```

> Source documents (PDFs, web pages, etc.) are preprocessed by you into the `text` field — the index ingests records, not raw files/URLs directly. To hand an agent whole files instead of indexing them, use `aix.File` (see `references/agents.md`).

> **`aix.Resource` is deprecated at 0.3.0 — use `aix.File`.** Verified by introspection: `aix.Resource is aix.File` is `True` (it is an alias, not a separate class), and touching the name emits a `DeprecationWarning` ("`Aixplain().Resource` is deprecated; use `Aixplain().File` instead"). The module-level `aixplain.v2.file.Resource` warns the same way. Nothing behaves differently — rename the symbol and move on.

### 3. Search directly

Use the **`query`** action, not `search` — same retrieval, and the records carry `id` (see the warning above).

```python
r = index.run(action="query", data={"query": "yellow fruit", "num_results": 5})
for rec in r.data:
    print(rec["id"], rec["text"], rec.get("score"))   # e.g. skua#chunk1 …
# ids carry a #chunk suffix — documents are split into chunks on upsert

# Limit the result count + metadata filters — use num_results, NOT top_k
r = index.run(action="query", data={
    "query": "headphones", "num_results": 5,
    "filters": [{"field": "category", "operator": "==", "value": "electronics"}],
})
```

> **Result-count key — use `num_results`. ⚠️ Confirmed by live testing — ours, then the PROD test.** `num_results` is the key the aiR service actually honours. `top_k` is **silently ignored**: the request succeeds and comes back `200`, the limit simply isn't applied, so you get the service default rather than an error telling you the key was wrong. Reproduced on PROD (2026-12-29) asking for a limit of **1**: `top_k: 1` returned **5** records, `num_results: 1` returned **1**. This is settled — not a hunch.
>
> The docs have **come round to this**: the knowledge-base page uses `num_results` in every search example and its troubleshooting table blames a short result list on "no `num_results` set". The SDK has **not**: `aixplain/v2/rlm.py` still builds its RAG queries as `{"query": …, "top_k": top_k}` (**still true at 0.3.0, line 1706**), so first-party RLM retrieval is passing the ignored key and silently taking the service default. Nothing in the SDK validates either key — both are untyped pass-throughs inside `data`. Write `num_results`, and if you inherit code using `top_k`, check the returned record count before assuming the limit took effect. (`num_results` is an upper bound, not a promise: with reranking on, `select_chunks: True` can return fewer — see **3b**.)

Filter conditions are combined with **AND**. Operators: `==`, `!=`, `>`, `<`, `>=`, `<=`, `in`, `not in` — pass a list as the `value` for `in`/`not in`, and a number or an ISO 8601 date for the comparisons. **Field names are case-sensitive**; the `metadata` action lists the valid ones.

Other documented actions — `get`, `delete`, `count`, `metadata`. `get` accepts a bare id string, and `count`/`metadata` need no `data` at all:

```python
index.run(action="get", data={"id": "doc1"})   # -> list of that document's chunks
index.run(action="get", data="doc1")     # bare string, equivalent to the above
index.run(action="delete", data={"id": "doc1"})   # removes every chunk of doc1
index.run(action="count")                 # no `data` -> {'status': 'success', 'data': 5} = chunk count
index.run(action="metadata")              # no `data` -> distinct values per metadata field, e.g.
                                          # {'type': ['simple','aggregate'], 'color': ['green','yellow','red']}
```

### 3b. Rerank results (new upstream)

A second retrieval pass: a reranker model reads the top vector hits, judges which actually answer the query, and reorders them. You turn it on **once for the index** with `set_defaults` — every later search is reranked with no extra parameter.

```python
index.run(action="set_defaults", data={"defaults": {"rerank": {"enabled": True}}})

effective = index.run(action="get_defaults", data={}).data["effective"]
print(effective["rerank.enabled"]["value"])    # True — get_defaults also reports where each value came from

r = index.run(action="search", data={"query": "something to drink from", "num_results": 3})
for rec in r.data:
    print(rec["text"], rec["score"])    # asked for 3, may get fewer — see select_chunks
```

| `rerank.*` | Default | Notes |
|---|---|---|
| `enabled` | `False` | `True` reranks **every** search of this index |
| `candidates` | `25` | top hits the reranker reads, `1`–`100`. Keep `candidates` × avg tokens per chunk under **128,000** (30 × 4,000 fits; 30 × 6,000 does not) |
| `input_fields` | `["content"]` | what the reranker reads per hit, in order. `"content"` is the chunk text; add metadata as `"meta.attributes.<field>"`. A hit missing a field is reranked on the ones it has |
| `select_chunks` | `True` | `True` returns only hits judged relevant — **a search can come back with fewer than `num_results`**. `False` always returns `num_results`, reordered |

```python
index.run(action="set_defaults", data={"defaults": {"rerank": {
    "enabled": True, "candidates": 30,
    "input_fields": ["meta.attributes.category", "content"],
    "select_chunks": False,
}}})

index.run(action="set_defaults", data={"defaults": {"rerank": None}})      # off + reset every rerank field
index.run(action="set_defaults", data={"defaults": {"rerank": {"enabled": None}}})   # reset just that field
```

Three things to watch:

- **`score` changes meaning.** After reranking it is the reranker's judgment, not the vector similarity — don't compare it against thresholds tuned on un-reranked scores.
- **The setting is stored on the index**, so it applies to every agent and every person who searches it; there is no per-search override yet. Turning it on is a change to shared state.
- **A "missing results" bug is now ambiguous.** Too few hits can mean no `num_results`, filters excluding matches, *or* the reranker dropping hits. Set `select_chunks: False` to rule reranking out.

> **No typed SDK surface.** Verified against 0.3.0: `rerank`, `set_defaults` and `get_defaults` appear **nowhere** in the installed package — they are reachable only through the generic untyped `index.run(action=…, data=…)` pass-through (which is how every index action works, so nothing is missing; it just means the SDK validates none of these field names). Whether reranking also applies to the undocumented `query` action is **untested** — the docs only say "every search".

### 4. Attach to an agent (agentic RAG)

Scope to read-only first, and **tell the agent in its instructions to search the index** — otherwise it may not call the tool.

```python
index.allowed_actions = ["search", "query"]   # read-only: no writing to or deleting from the index
agent = aix.Agent(
    name="Product Assistant",
    description="Helps users find products.",
    instructions="Search the product index to answer questions. Include price and category.",
    tools=[index],
)
agent.save()
print(agent.run("Find affordable electronics under $200.").data.output)
```

> **⚠️ `allowed_actions` also gags you, not just the agent.** The check is **client-side** — `Tool._validate_params` rejects the call before any request goes out (`Action 'get' is not allowed for this tool. Allowed actions: [...]`, `aixplain/v2/tool.py:608` at 0.3.0). So once you scope an index down for an agent, your own `index.run(action="get", …)` starts failing. Reset with `index.allowed_actions = []` before running other actions yourself. (Related, same file: when `allowed_actions` holds exactly **one** entry, `run()` fills `action` in for you.)
>
> Scoping an index for retrieval therefore means `["search", "query"]`, or just `["query"]` — a bare `["search"]` (what the docs use) also locks you out of `query`, and of `get_defaults`/`set_defaults` if you later want reranking.

> Only **vector** semantic search is documented for the index tool. The platform also describes graph and SQL retrieval (GraphRAG) at a higher level, but those aren't exposed as distinct index-tool modes in the SDK docs — use the SQL integrations (`references/tools-integrations.md`) for relational data.

## Memory

| Type | Mechanism | Scope |
|---|---|---|
| Short-term / session | `aix.Session` — see **`references/agents.md`** | one conversation |
| Long-term, cross-session | Shared Memory tool | durable across runs/sessions |
| Shared across agents | Shared Memory tool attached to multiple agents | any agent holding the tool |

### Session memory (short-term) — not covered here

Multi-turn conversation state is no longer a memory-side concern: it is `aix.Session`, passed as `agent.run(session=...)`. **See `references/agents.md`** for the whole session lifecycle and API (and `references/deployment-access.md` for the REST wire field).

### Shared memory (long-term / cross-agent)

> **Where this lives upstream.** Shared Memory no longer has its own docs page — it was folded into the **Sessions** page (`docs/assets/agents/sessions.md`, under "Share memory across sessions"). Treat that page as the source for both; the session lifecycle itself is covered in **`references/agents.md`**, not here.

aiXplain-managed, persists across runs and sessions, no third-party key (connecting it just creates a private aiXplain-managed tool asset in your workspace). Integration path `aixplain/shared-memory/aixplain`; marketplace asset `69a59de88e25a303cbf1b8c6` (`https://app.aixplain.com/marketplace/integrations/69a59de88e25a303cbf1b8c6`) — **unchanged**.

Model: it is a single **text buffer** of facts. The agent appends to it when the user says something durable and reads the whole thing at the start of each run, which is why an agent answers from it with **no session and no history** in play.

```python
shared = aix.Tool(
    integration="aixplain/shared-memory/aixplain",
    name="Account Memory",
    description="Persistent memory for account context.",
    config={
        "max_memory_size": 256,                         # words; default 1028
        # default is "forget" (drops oldest lines); "summarize" compresses via the manager model
        "size_management_policy": "summarize",
        "memory_manager_model": "6895d6d1d50c89537c1cf237",  # optional; see note below
    },
    allowed_actions=["insert", "get", "update", "optimize"],
)
shared.save()

shared.run(action="insert", data={"content": "ACME Corp prefers weekly updates."})
shared.run(action="get", data={})            # -> whole buffer as text in .data
shared.run(action="update", data={"content": "…"})   # REPLACES the whole buffer
shared.run(action="optimize", data={})       # compress/clean up via the manager model
```

| Action | What it does |
|---|---|
| `insert` | Appends `content` to the buffer |
| `get` | Returns the whole buffer as text |
| `update` | **Replaces** the whole buffer with `content` |
| `optimize` | Compresses and cleans up the buffer with the memory manager model |

`update` is newly documented — the retired page listed only `insert` / `get` / `optimize`. It is destructive by design; don't hand it to an agent unless overwriting is the point.

Config fields (all optional, all set at creation):

| Field | Default | Notes |
|---|---|---|
| `max_memory_size` | `1028` | Maximum buffer size in **words**. The retired page added: max accepted `4096`, and it falls back to `1028` if missing, invalid, or `< 1`. The new page states only the default — treat the `4096` ceiling as unconfirmed. |
| `size_management_policy` | `"forget"` | Past the limit, `"forget"` drops the oldest lines; `"summarize"` compresses older content with the manager model. |
| `memory_manager_model` | platform default | Asset id or name of the LLM used by `"summarize"` **and** by `optimize`. The retired page pinned this default to GPT-5 Mini (`6895d6d1d50c89537c1cf237`); the new page says only "platform default", so **don't assume that id is still what you get** — pass it explicitly if you need that model. |

Inspect what each action takes with `Tool.list_inputs(*actions)`:

```python
for action in shared.list_inputs("insert", "get", "optimize"):
    print(action.name, [(p.code or p.name, p.required) for p in action.inputs or []])
# get      -> identifier (optional)
# insert   -> content (required), identifier (optional)
# optimize -> identifier (optional)
```

Per-user isolation: pass an `identifier` to read and write a **separate buffer per end user** — on `insert`, `get` and `optimize` alike (e.g. `data={"identifier": "customer-123", "content": "..."}`). It is a runtime-only field: not a `config` key, and it does not appear in the Studio connect dialog (Studio is being replaced by aixplain Desktop; this dialog has no confirmed Desktop equivalent yet). A buffer is **empty (`''`) until something is written under its identifier** — an unknown identifier reads back blank rather than erroring, so a typo looks like amnesia, not a failure.

Attach the tool to one or more agents (often `allowed_actions=["insert"]`) and the stored context is injected into the agent's prompt:

```python
agent = aix.Agent(name="Support Agent", description="...", instructions="...", tools=[shared])
agent.save()
agent.run(query="What pattern should we use for ACME Corp?")
```
