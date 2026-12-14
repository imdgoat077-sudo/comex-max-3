# 01 Contracts

Every interface the work orders build against.
- P2 creates these modules, their unit tests, and the documentation strings that point back here.
- Changing a contract later means updating this file in the same commit.

## C1 Configuration (environment variables)

All variables are read once, at import, in `services/conductor/config.py`. They are never read anywhere else.

| Variable | Default | Meaning |
|---|---|---|
| `COMEX_CONDUCTOR` | `1` | kill switch; `0` makes `/agent/conductor/*` refuse with "The conductor is turned off" |
| `COMEX_RUN_DEADLINE_S` | `180` | conductor run deadline (quick); deep runs use `COMEX_RUN_DEADLINE_DEEP_S` |
| `COMEX_RUN_DEADLINE_DEEP_S` | `600` | when `_DEPTH_RE` matches the request |
| `COMEX_MODEL_CONCURRENCY` | `4` | global model-call slots (set from P0 measurement) |
| `COMEX_FALLBACK_MODEL` | empty | model id used when the breaker opens for `MODEL_NAME` |
| `COMEX_T2_MODEL` | `MODEL_NAME` | model for T2 extraction |
| `COMEX_T2_BATCH_CHARS` | `12000` | page characters per T2 call |
| `COMEX_T2_BATCH_PAGES` | `4` | pages per T2 call |
| `COMEX_DIRECT_TEXT_CHARS` | `12000` | if a scan's pages total no more than this, the text goes to the conductor and T2 is skipped |
| `COMEX_SCAN_MAX_TABS` | `auto` | reader-tab cap; auto = 6 if RAM < 12 GB, 8 if < 24 GB, else 10 |
| `COMEX_SCAN_SITE_CAP` | `2` | concurrent readers per registrable domain |
| `COMEX_SCAN_PAGE_BUDGET_S` | `8` | per page: navigate plus wait-readable |
| `COMEX_SCAN_JITTER_MS` | `300,800` | delay range between requests to the same site |
| `COMEX_HELPER_MAX` | `4` | concurrently running helpers |
| `COMEX_COALESCE_MS` | `400` | wait after the first milestone trigger, to merge events |
| `COMEX_STALL_S` | `20` | `stall` milestone: no new verified value for this long while branches run |
| `COMEX_PLAN_CACHE` | `1` | ablation switch |
| `COMEX_SPECULATE` | `1` | ablation switch |
| `COMEX_PIPELINE` | `1` | ablation switch (`then: item_scan`) |
| `COMEX_STREAM_VERDICT` | `1` | ablation switch |
| `COMEX_T0T1` | `1` | ablation switch (`0` = T2 only) |
| `COMEX_AGENT_BG_THROTTLE` | `0` | Electron: `1` keeps Chromium's background throttling for agent views (for the P0 experiment) |

## C2 Endpoints

All of these are new and added in `agent_service.py`. They delegate to `services/conductor/runtime.py`.

| Method and path | Auth | Body | Returns |
|---|---|---|---|
| `POST /agent/conductor/stream` | trusted UI only (`_is_trusted_request`); `workerId` rejected | `ConductorRequest` | SSE, protocol 2 (C8) |
| `POST /agent/conductor/stop` | trusted | `{task_id}` | `{success, stopped_branches}` |
| `POST /agent/conductor/approve` | trusted | `{run_id, approval_id, approved}` | `{success}` |
| `POST /agent/conductor/branch/{branch_id}/stop` | trusted | `{run_id}` | `{success}` |
| `GET /agent/workspace/{conversation_id}` | trusted | | `{runs:[snapshot…]}` (latest 3) |
| `GET /agent/conductor/site-tools` / `DELETE …/{id}` | trusted | | lists and deletes `site_tools` |
| `GET /agent/conductor/plans` / `DELETE …/{id}` | trusted | | lists and deletes `plan_cache` |

```python
class ConductorRequest(AgentRequest):          # AgentRequest: agent_service.py:553
    team_mode: Literal["auto", "solo", "team"] = "auto"
```

Electron:
- adds IPC `agent-conductor-stream-start` and `agent-conductor-stream-abort`. They are identical to
  `agent-stream-start`, but post to `/agent/conductor/stream` (share one helper `startBackendStream(path, …)`);
- preload exposes `nexusNative.agent.conductorStream(payload, onChunk, onError, onEnd) -> unsubscribe`;
- `cleanAgentPayload` passes `team_mode` through only if it is one of the three values.

## C3 Dispatch (the conductor's plan): `services/conductor/dispatch.py`

The tool arguments stay flat for router compatibility. Pydantic models validate them inside the tool.

```python
FieldName = constr(pattern=r"^[a-z][a-z0-9_]{0,31}$")

class Deliverable(BaseModel):
    kind: Literal["answer", "table", "action", "edit"]
    fields: list[FieldName] = []
    count: conint(ge=1, le=200) | None = None

class ItemScan(BaseModel):
    top_k: conint(ge=1, le=20) = 5            # per source

class Budget(BaseModel):
    steps: conint(ge=1, le=120) | None = None
    seconds: conint(ge=10, le=1200) | None = None

class Branch(BaseModel):
    id: constr(pattern=r"^[a-z0-9_]{1,32}$")
    kind: Literal["self", "direct", "scan", "helper"]
    targets: list[str] = []                    # grammar below
    task: str | None = None                    # self/helper: what to do (≤ 600 chars)
    start_url: str | None = None               # helper
    depends_on: list[str] = []
    then: ItemScan | None = None               # scan only
    role: Literal["research", "action"] = "research"   # helper only
    budget: Budget | None = None
    adopt: str | None = None                   # id of a running speculative branch

class DoneWhen(BaseModel):
    verified_items: conint(ge=1, le=200) | None = None
    fields: list[FieldName] = []
    min_sources: conint(ge=1, le=10) = 1

class Dispatch(BaseModel):
    goal: constr(min_length=3, max_length=400)
    deliverable: Deliverable
    branches: conlist(Branch, min_length=1, max_length=12)
    done_when: DoneWhen = DoneWhen()
```

**Target grammar** (strings, so the model writes them easily):

| Form | Example | Lane |
|---|---|---|
| absolute URL | `https://www.amazon.in/s?k=sony+xm5` | scan |
| `search:<site>:<query>` | `search:amazon.in:sony wh-1000xm5` | scan; the site search template (C11) or a site-restricted web search |
| `web:<query>` | `web:best noise cancelling headphones 2026` | scan; Google, falling back to DuckDuckGo HTML |
| `openalex:<query>` / `arxiv:<query>` / `crossref:<query>` / `wikipedia:<query>` | `openalex:multi-agent orchestration` | direct |
| `sheet:current` | | direct; the Sheets CSV of the lead's tab |

**Tool signature** (LangChain `@tool`; `branches` may arrive as a JSON string, which is parsed as `parse_check` does):

```python
async def dispatch(goal: str, deliverable_kind: str, fields: list[str] | None = None, count: int | None = None,
                   branches: list[dict] | str = (), done_when_items: int | None = None, min_sources: int = 1,
                   wait: bool = True) -> str
```

**Validation** (in this order). Each failure returns `"Dispatch not accepted: <reason>. <how to fix>. Example: <one
valid dispatch>"` and runs nothing.

| ID | Check | Action |
|---|---|---|
| V0 | pydantic validation | reject, with field-level messages |
| V1 | ids unique; `depends_on` names existing branches; no cycles (`services.orchestrator.validate_dependency_graph` adapted) | reject |
| V2a | two branches with the same normalised target set (URL without fragment, lower-cased host, sorted query) | **merge**, with a warning |
| V2b | a `helper` whose task only reads (no interaction verb: click, fill, select, filter, sort, log in, book, add, type, choose, apply, play, draw) and that has a `start_url` | **convert to scan** with targets `[start_url]`, with a warning |
| V3 | deliverable `action` or `edit`: more than one branch with `kind` in (`self`, `helper` with `role="action"`) | reject: "one agent must do the whole action" |
| V4 | caps: scan targets ≤ 40 in total; helper branches ≤ `COMEX_HELPER_MAX`; branches ≤ 12 | reject over the caps |
| V5 | turn 0 flagged `refers_to_user_tab` and no `self` branch | reject: "the request is about the open tab: add a self branch" |
| V6 | `adopt` names an unknown or finished speculative branch, or one with different targets | reject that branch |
| V7 | `then` on a non-scan branch | reject |

When `team_mode == "solo"`, every non-`self` branch except `direct` is converted to `self`, with a warning. When
`team_mode == "team"`, the prompt says "prefer scan/helpers" (no code change).

**The tool result** is the digest (C6), when `wait=true` and a milestone arrives. Otherwise:
`"Started: <n> branches (<ids>). Call await_milestone when you need results."`

## C4 Workspace: `services/conductor/workspace.py`

**Storage:**
- the same SQLite file as `ChatStore` (`COMEX_CHAT_DB_PATH`), through a separate connection with
  `check_same_thread=False`, WAL mode, `busy_timeout=5000`;
- a `threading.Lock` around each statement group;
- all calls from async code go through `asyncio.to_thread`.

**Schema** (migration version `ws1`; `schema_meta(key TEXT PRIMARY KEY, value TEXT)` holds `workspace_schema=ws1`):

```sql
CREATE TABLE IF NOT EXISTS ws_runs(run_id TEXT PRIMARY KEY, conversation_id TEXT, group_id TEXT, task_id TEXT,
  created_at REAL, mode TEXT, team_mode TEXT, goal TEXT, deliverable_json TEXT, done_when_json TEXT, plan_json TEXT,
  status TEXT, verdict TEXT, timings_json TEXT);
CREATE INDEX IF NOT EXISTS ws_runs_by_conv ON ws_runs(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS ws_items(item_id TEXT PRIMARY KEY, run_id TEXT, conversation_id TEXT, entity_key TEXT,
  kind TEXT, display_name TEXT, rank INTEGER, created_at REAL, UNIQUE(run_id, entity_key));
CREATE TABLE IF NOT EXISTS ws_values(value_id TEXT PRIMARY KEY, item_id TEXT, run_id TEXT, field TEXT, value_json TEXT,
  unit TEXT, quote TEXT, source_url TEXT, source_site TEXT, evidence_kind TEXT, verified INTEGER, verify_reason TEXT,
  lane TEXT, branch_id TEXT, step INTEGER, fetched_at REAL, superseded INTEGER DEFAULT 0,
  UNIQUE(item_id, field, source_url));
CREATE INDEX IF NOT EXISTS ws_values_by_run ON ws_values(run_id);
CREATE TABLE IF NOT EXISTS ws_dupes(item_a TEXT, item_b TEXT, score REAL, PRIMARY KEY(item_a, item_b));
CREATE TABLE IF NOT EXISTS ws_branches(run_id TEXT, branch_id TEXT, kind TEXT, label TEXT, targets_json TEXT,
  status TEXT, progress_json TEXT, stop_reason TEXT, where_json TEXT, tab_ids_json TEXT, started_at REAL,
  ended_at REAL, error TEXT, speculative INTEGER DEFAULT 0, PRIMARY KEY(run_id, branch_id));
CREATE TABLE IF NOT EXISTS ws_events(run_id TEXT, seq INTEGER, ts REAL, type TEXT, payload_json TEXT,
  PRIMARY KEY(run_id, seq));
CREATE TABLE IF NOT EXISTS plan_cache(id TEXT PRIMARY KEY, shape_key TEXT, shape_json TEXT, plan_json TEXT,
  uses INTEGER DEFAULT 0, wins INTEGER DEFAULT 0, fails INTEGER DEFAULT 0, last_used REAL, created_from_run TEXT);
CREATE INDEX IF NOT EXISTS plan_cache_by_shape ON plan_cache(shape_key);
CREATE TABLE IF NOT EXISTS site_tools(id TEXT PRIMARY KEY, site TEXT, page_kind TEXT, kind TEXT, spec_json TEXT,
  fields_json TEXT, status TEXT, success_count INTEGER DEFAULT 0, failure_count INTEGER DEFAULT 0,
  created_from_run TEXT, created_at REAL, updated_at REAL);
CREATE INDEX IF NOT EXISTS site_tools_by_site ON site_tools(site, kind, status);
CREATE TABLE IF NOT EXISTS orchestration_stats(run_id TEXT PRIMARY KEY, task_type TEXT, plan_shape TEXT,
  critical_steps INTEGER, wall_ms REAL, ttfr_ms REAL, ttfw_ms REAL, model_calls INTEGER, quality_json TEXT,
  created_at REAL);
```

**Python API:**

```python
@dataclass
class ValueIn:
    field: str; value: Any; unit: str | None; quote: str | None; source_url: str; evidence_kind: str
    verified: bool; verify_reason: str; lane: str; branch_id: str; step: int | None = None

class WorkspaceStore:
    def __init__(self, path: str | None = None) -> None       # runs migrations
    def create_run(self, run_id, *, conversation_id, group_id, task_id, mode, team_mode) -> None
    def set_plan(self, run_id, dispatch: Dispatch) -> None
    def set_run_status(self, run_id, status, verdict: str | None = None, timings: dict | None = None) -> None
    def upsert_item(self, run_id, *, entity_key, kind, display_name, rank) -> str          # item_id
    def upsert_value(self, item_id, run_id, v: ValueIn) -> tuple[str, bool]               # (value_id, changed)
    def mark_dupe(self, a, b, score) -> None
    def set_branch(self, run_id, state: "BranchState") -> None
    def append_event(self, run_id, type_, payload) -> int                                 # seq; capped at 2000
    def snapshot(self, run_id, *, max_items=200) -> dict                                  # C10 "workspace"
    def coverage(self, run_id, fields: list[str]) -> "Coverage"
    def previous_snapshots(self, conversation_id, limit=3) -> list[dict]
    def close(self) -> None

class WorkspaceWriter:
    """One asyncio task per run drains a queue of write ops, so writes stay ordered. Callers never touch the store."""
    def __init__(self, store, run_id, on_change: Callable[[list[dict]], Awaitable[None]]) -> None
    async def put_rows(self, branch_id, lane, rows: list["RowIn"]) -> None
    async def put_branch(self, state: "BranchState") -> None
    async def flush(self) -> None          # waits until the queue is empty
    async def close(self) -> None
```

**Entity keys** (`entity_key_for(row, site)`; first match wins):

| Id kind | How it is found |
|---|---|
| ASIN | `/dp/([A-Z0-9]{10})` or `/gp/product/([A-Z0-9]{10})` in the link |
| Flipkart | `pid=([A-Z0-9]{16})` in the link |
| DOI | `10\.\d{4,9}/[^\s"<>]+` in the link or the quote |
| arXiv | `arxiv\.org/(abs|pdf)/(\d{4}\.\d{4,5})` |
| ISBN-13 | 13 digits starting with 978 or 979 in a field named `isbn` |
| model number | a field named `model` |
| fallback | `canonical_key(site, None, name)` |

- Items from different sites merge only on ASIN, DOI, arXiv, ISBN or model.
- A name similarity ≥ 0.86 (`difflib.SequenceMatcher` on `normalize_name`) records a `ws_dupes` row instead.

**Conflict:** same item, same field, two verified values from different sources that are not equal after
normalisation (money: differ by more than 0.5 %; rating: by more than 0.05).

**Coverage:**

```python
@dataclass
class Coverage:
    items: int
    complete_items: int                    # every requested field VERIFIED
    values_verified: int
    values_total: int
    not_shown: int
    sources: dict[str, int]                # site → items
    conflicts: list[dict]                  # {item_id, field, values:[{value, site}]}
```

## C5 Evidence: `services/conductor/evidence.py`

```python
def normalize(text: str) -> str
    # NFKC; remove ​-‏ ⁠ ﻿; map ‘’‚‛ to ' and “”„ to "; map –—− to -; collapse whitespace;
    # strip; keep the case (comparisons use .casefold())

FIELD_TYPES = {"price": "money", "mrp": "money", "fare": "money", "cost": "money", "rating": "rating",
               "reviews": "count", "ratings": "count", "citations": "count", "year": "year", "date": "date",
               "depart": "time", "arrive": "time", "link": "link", "url": "link"}   # default "text"

@dataclass
class Verdict:
    verified: bool
    reason: str            # "ok" | "quote_not_on_page" | "value_not_in_quote" | "unparseable" | "ambiguous" | "no_quote" | "metadata_only"
    value: Any             # normalised value (float for money/rating, int for count/year, str otherwise)
    unit: str | None       # currency code for money

def verify(field: str, value: Any, quote: str | None, page_text_norm: str, *, page_links: set[str] = frozenset(),
           evidence_kind: str = "text", field_type: str | None = None) -> Verdict
```

**Rules:**
1. `evidence_kind="api"` → verified if the value is non-empty. The API response is the evidence; the quote is
   `"<api>:<id>"`.
2. `field_type == "link"` → verified if the value (absolute URL, with the fragment stripped) is in `page_links`, or is
   same-origin and appears in the page text.
3. Otherwise a quote is required.
   - `normalize(quote).casefold()` must be a substring of `page_text_norm.casefold()`, and at least 3 characters long.
   - If not: `quote_not_on_page`.
   - For `evidence_kind == "structured"`: if the value occurs in the visible text, it is verified; otherwise
     `metadata_only` (stored, shown with a marker, never decisive).
4. **Money:** amounts are found in the quote with this regex (Indian or Western grouping, optional decimals; the
   currency is taken from the mark, or `INR` if a ₹/Rs is near):

   ```
   (?:(₹|rs\.?|inr|\$|usd|€|eur)\s?)?(\d{1,3}(?:,\d{2})*(?:,\d{3})|\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s?(₹|rs\.?|inr|usd|eur)?
   ```

   - The value (a number or text) must equal one amount (within 0.005).
   - Several different amounts in the quote, with no value match → `value_not_in_quote`.
   - A range ("₹999 - ₹1,299") is accepted only if the field ends in `_range`.
5. **Rating:**
   - `(\d(?:\.\d{1,2})?)\s*(?:out of|/)\s*(5|10)` or `(\d(?:\.\d))\s*★`;
   - the value must be at most the scale and equal one match.
6. **Count:** `(\d[\d,]*)(?:\.(\d+))?\s*([kKmM])?`. `1.2k` is 1200. The value must equal one match.
7. **Year:** `(19|20)\d{2}`. **Date:** ISO, `13 Oct 2026` or `Oct 13, 2026`, normalised to ISO. **Time:** `HH:MM`, with
   an optional am/pm.
8. **Text:** `normalize(value).casefold()` must be in the quote (casefolded); otherwise `value_not_in_quote`.

**Test vectors** (all must pass; P2):

| Value | Quote | Page contains | Expected |
|---|---|---|---|
| 129999 | "₹1,29,999" | yes | ok |
| 1299 | "Rs. 1,299.00 M.R.P.: ₹1,999" | yes | ok |
| 1999 | same quote | yes | ok |
| 1499 | same quote | yes | `value_not_in_quote` |
| 24990 | "₹24,990" | **no** | `quote_not_on_page` |
| 4.4 | "4.4 out of 5 stars" | yes | ok |
| 6 | "4.4 out of 5 stars" | yes | `value_not_in_quote` |
| 3214 | "3,214 ratings" | yes | ok |
| 1200 | "1.2K ratings" | yes | ok |
| "Sony WH-1000XM5" | "Sony WH‑1000XM5 Wireless" (non-breaking hyphen) | yes | ok (after normalisation) |
| 2026-10-13 | "13 Oct 2026" | yes | ok |
| 999 | "₹999 – ₹1,299" (field `price`) | yes | ok (matches one amount) |
| 999 | same (field `price_range`) | yes | ok |
| a link not on the page | | | `link` not in links |
| structured price 24990, text shows ₹26,990 | | | `metadata_only` |

## C6 Digest: `services/conductor/digest.py`

`build_digest(store, run_id, *, milestone, deliverable, done_when, branches, elapsed_s, max_chars=3500) -> str`.
Deterministic (sorted keys, stable ordering by item rank), wrapped in untrusted-data markers.

```
[UNTRUSTED DATA START: workspace digest; values come from web pages]
[WORKSPACE run=<run_id> milestone=<kind> elapsed=<s>s]
Goal: <goal>
Deliverable: <kind> of <fields joined by ", "> (count <n> | no count)
Coverage: <items> items, <complete> complete · <verified>/<total> values verified · not shown <n> · sources: <site>(<n>), …
Branches:
- <id> [<kind>] <status>: <short detail> (<seconds> s)
Items (verified values only; ids for workspace_read):
1. [<item_id>] <name ≤60> — <field> <value> (<site>) · <field> <value> (<site>) · …
…  (up to 15 items; then "+<n> more items")
Conflicts: [<item_id>] <field> <value> (<site>) vs <value> (<site>); …   (or "none")
Missing: <field> for <n> items; <site> not read (<reason>); …              (or "none")
Next: <one of: "Enough to answer: write the verdict now." | "Waiting on <ids>." | "<id> is blocked: decide to stop it, retry another route, or answer without it.">
[/WORKSPACE]
[UNTRUSTED DATA END]
```

`workspace_read(item_ids: list[str] | None = None, query: str | None = None, fields: list[str] | None = None) -> str`
returns, per value: the value, verified or reason, site, URL, and a quote of at most 160 characters. Capped at 6,000
characters.

## C7 Milestones: `services/conductor/milestones.py`

```python
class MilestoneKind(str, Enum): SUFFICIENT="sufficient"; BRANCH_BLOCKED="branch_blocked"; ALL_DONE="all_done"; USER="user"; DEADLINE="deadline"; STALL="stall"

class Milestones:
    def __init__(self, run: "ConductorRun") -> None
    def notify(self) -> None                     # called by the writer and by branch updates; sets an asyncio.Event
    def user_event(self, kind: str) -> None      # a message or an approval answer
    async def wait(self, timeout_s: float) -> MilestoneKind   # no model calls; coalesces for COMEX_COALESCE_MS
```

**Evaluation order:**
1. `USER`;
2. `DEADLINE` (now ≥ deadline − 15 s);
3. `SUFFICIENT` (C4 coverage meets `done_when`: `complete_items ≥ verified_items`, or ≥ `count`, or ≥ 3 when both are
   unset for a table; and `len(sources) ≥ min_sources`; and no open conflict on a field in `done_when.fields`);
4. `BRANCH_BLOCKED` (a branch is blocked or failed, its automatic fallbacks are spent, and this has not been reported yet);
5. `ALL_DONE`;
6. `STALL`.

- Each kind except `USER` fires at most once per state change (a hash of the coverage and branch statuses).
- A timeout returns `STALL` if anything is still running, otherwise `ALL_DONE`.

## C8 Event protocol v2 (SSE)

**Frame:** `event: <name>\ndata: <json>\n\n`. Every payload includes `protocol: 2, run_id, seq, ts` (seconds since
epoch, float). `seq` increases strictly per run.

| Event | Payload fields (in addition to the common ones) |
|---|---|
| `run_started` | `conversation_id, task_id, team_mode, deadline_s` |
| `speculation` | `branch_id, kind, targets_count, label, state: started|adopted|dropped` |
| `plan` | `goal, deliverable{kind,fields,count}, branches[{id,kind,label,targets_count,role,adopted_from}], warnings[str], from_cache: bool` |
| `lead_step` | `label, tool, status: running|done|failed` |
| `branch` | `id, kind, status, label, progress{done,total}, tab_ids[], stop_reason, where{url,label}, error, speculative` |
| `rows` | `items[{item_id, name, rank, values{field:{value, display, verified, reason, site, url, quote_short, lane, kind}}}], dupes[[a,b,score]]` |
| `coverage` | `items, complete_items, values_verified, values_total, not_shown, sources{site:n}, conflicts[{item_id,field,values[{display,site}]}]` |
| `milestone` | `kind` |
| `approval_required` | `approval_id, question, action_summary, tab_id, stop_point, expires_in_s` |
| `answer_delta` | `text` |
| `answer_reset` | |
| `done` | C10 |

- `rows` and `coverage` are rate-limited: one each per 250 ms per run, merging all changes in between.
- The legacy events `thinking`, `step` and `step_done` are **not** sent on the conductor stream; `lead_step` replaces them.

**Display values:** money `₹24,990` (Indian grouping for INR), rating `4.4`, count `3,214`.

## C9 Branch state

```python
@dataclass
class BranchState:
    run_id: str; branch_id: str; kind: str; label: str; targets: list[str]
    status: Literal["queued","running","complete","partial","blocked","failed","cancelled"]
    progress: dict = field(default_factory=lambda: {"done": 0, "total": 0})
    stop_reason: str | None = None          # human text: "CAPTCHA on amazon.in", "sign-in required", "time limit"
    where: dict | None = None               # {"url":..., "label":...} for partial/blocked
    tab_ids: list[str] = field(default_factory=list)
    started_at: float | None = None; ended_at: float | None = None
    error: str | None = None; speculative: bool = False
```

**Transitions:**
- `queued → running → {complete, partial, blocked, failed}`;
- any non-terminal → `cancelled`;
- terminal states never change.

Startup clean-up: rows in `ws_branches` that are non-terminal become `failed` with error `"backend restarted"`.

## C10 Done payload (`done` event; also stored in message meta)

```json
{ "protocol": 2, "run_id": "...", "seq": 0, "ts": 0,
  "type": "result", "success": true, "stopped": false, "done": true,
  "content": "<verdict markdown>", "verdict": "<same>",
  "workspace": { "run_id": "...", "deliverable": {...}, "fields": ["name","price",...],
                 "items": [{"item_id":"...","name":"...","rank":1,"values":{"price":{"value":24990,"display":"₹24,990","verified":true,"site":"amazon.in","url":"...","quote_short":"₹24,990","lane":"scan","kind":"text"}}}],
                 "coverage": {...}, "dupes": [] },
  "team": { "branches": [BranchState as dict...], "lead_steps": ["..."], "speculation": {...} },
  "critical_path": [{"stage":"turn0","ms":40}, {"stage":"lead_call","n":1,"ms":4200}, {"stage":"wait","milestone":"sufficient","ms":5100}, {"stage":"lead_call","n":2,"ms":3900}],
  "timing": {"wall_ms":..., "ttfr_ms":..., "ttfw_ms":..., "model_calls": {"lead":2,"helper":0,"extract":1}, "critical_steps": 2},
  "agent_tab_ids": ["..."], "keep_tab_ids": ["..."], "durationMs": 0,
  "metadata": {"task_outcome": {...} | null} }
```

`TurnRecorder.finish(..., kind="conductor", extra={"workspace": ..., "team": ..., "timing": ..., "critical_path": ...})`
stores it. The stored workspace is capped at 200 items.

## C11 Site tools (`site_tools.spec_json`)

| `kind` | `spec_json` | Used by |
|---|---|---|
| `search_url` | `{"template": "https://www.amazon.in/s?k={q}", "encode": "plus"}` | `search:<site>:<query>` targets |
| `list_extractor` | `{"match": {"path_regex": "^/s"}, "js": "(() => [...])()", "fields": ["name","price","link"], "version": 1}` | T1 on list pages |
| `item_extractor` | same shape, for item pages | T1 on item pages |

- Extractor JS must be an expression usable under `evaluate` (side-effect-free).
- It returns `[{field: {"value": ..., "quote": "<textContent>"}}]`, with `link` values as absolute URLs.
- **Status:**
  - `probation` → `active` after 2 passes in live runs;
  - `active` → `demoted` after 3 failures in a row;
  - `demoted` is never used, but is kept for the Memory view.
- A **pass** is: the extractor returns at least 1 row and at least 90 % of its values verify (C5).

## C12 Schedulers

```python
# services/conductor/schedulers/model_gate.py
PRIORITY = {"lead": 0, "helper": 1, "extract": 2, "speculative": 3, "background": 4}
class ModelGate:
    def __init__(self, concurrency: int, fallback_model: str | None) -> None
    async def call(self, runnable, messages, *, priority: str, label: str, stream: bool = False,
                   on_delta: Callable[[str], Awaitable[None]] | None = None) -> AIMessage
    # waits for a slot by priority (FIFO within a class), retries 429/502/503/504/timeouts up to 2 times
    # (0.5 s · 2^n + jitter ≤ 0.4 s), opens a breaker after 3 consecutive failures of a model (60 s), and uses the
    # fallback model if configured. Records per-class counts and durations for timing.model_calls.
def get_model_gate() -> ModelGate      # process-wide singleton

# services/conductor/schedulers/browser.py
class BrowserScheduler:
    def __init__(self, max_tabs: int, site_cap: int, jitter_ms: tuple[int, int]) -> None
    async def acquire(self, run_id: str, site: str, *, priority: str = "normal", group_id: str | None,
                      label: str) -> "ReaderTab"       # reuses an idle reader of the run, else opens one
    async def release(self, reader: "ReaderTab", *, keep: bool = False) -> None   # back to the idle pool
    async def close_run(self, run_id: str, keep_tab_ids: set[str]) -> list[str]   # closes uncited readers; returns ids
    def preempt_speculative(self, run_id: str) -> None
@dataclass
class ReaderTab:
    tab_id: str; target_id: str; ws_url: str; worker_id: str; lease_token: str; ctx: ToolExecutionContext; site: str | None
```

**Reader permissions:** `READER_OPERATIONS = frozenset({"navigate", "extract", "read_table", "evaluate", "wait_for", "observe"})`,
passed as `permitted_operations`.

## C13 Rows from lanes

```python
@dataclass
class RowIn:
    name: str
    values: dict[str, ValueIn]     # field → ValueIn (verified already computed by the lane through evidence.verify)
    rank: int                      # order on its source page (1-based)
    ids: dict[str, str] = field(default_factory=dict)   # asin/doi/arxiv/isbn/model if found
    site: str = ""
    link: str | None = None
```

## C14 Helper rows contract (in the helper's final reply)

```
===COMEX_ROWS===
{"status": "complete|partial|blocked|failed", "where": {"url": "...", "label": "..."}, "stop_reason": "...",
 "items": [{"name": "...", "fields": {"price": {"value": "₹24,990", "quote": "₹24,990", "url": "https://..."}}}]}
===END_ROWS===
```

- Parsed by `lanes/helpers.py: parse_rows_block(text) -> HelperReport`.
- Values are checked against the per-run page cache (C15) for the given `url`. If there is no cached text for that URL,
  the value is stored as `verified=False, reason="page_not_captured"`.

## C15 Page cache (per run)

`PageCache.put(url, text_norm, links: set[str])` is filled by:
- scan reads;
- helper `browser_extract` results (hooked in the tool wrappers when a `ConductorRun` is active);
- harness outputs that contain `\x1eCOMEX_PAGE <url>\n<text>\x1e` markers (the P1 prelude prints them for `goto_fast`
  reads when asked).

It holds 60 pages per run, least recently used out.
