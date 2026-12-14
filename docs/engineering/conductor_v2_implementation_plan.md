# Conductor v2: implementation plan

**The detailed, executable version for an implementing agent is in `conductor_v2/` (start at `conductor_v2/README.md`).
This file is the overview.**

Status: plan only. Nothing here is implemented yet. Written 2026-10-13 for the active project (`Comex copy 19 - Cursor Multi - 2 copy 2`, branch `feature/browser-tab-manager`).
Design: `conductor_orchestration_proposal_v2.md`, chosen by the user. Fallback design: `conductor_orchestration_proposal.md` (v1).

---

## 0. Ground rules

These apply to every phase.

1. **Behind a switch until the gate passes.**
   - Backend: `COMEX_ORCHESTRATION=v1|conductor`, default `v1`.
   - Per request: `orchestration: "conductor"`, sent from a setting in Memory > Settings ("Orchestration: Current / Conductor (preview)").
   - The current single agent and the Multi pipeline keep working, unchanged, until phase 10.
2. **Small, reviewable commits.** Each commit carries its tests and has the full suite green before it lands.
3. **No claim without evidence.** "Works" means:
   - an automated test passed;
   - a check in an isolated live stack passed, both written down in the phase report.
   - Mocked tests are never reported as live verification.
4. **Isolated live testing only:**
   - Vite on 5174 (`VITE_COMEX_AGENT_URL`);
   - backend on 8011 with temporary databases;
   - Electron with `COMEX_CDP_PORT=9333`, `COMEX_USER_DATA` set to a temp folder, `COMEX_TEST_HOOKS=1`.
   - Before any task is submitted, a harmless request proves the target is the test backend.
   - Nothing is ever driven through the user's running app.
5. **Live model calls, backend restarts and benchmark series need the user's go-ahead.** Every series records its date, its commit and the router state.
6. **Standing decisions:**
   - the harness stays unsandboxed, with full CDP;
   - visible agent tabs;
   - approval before consequential actions;
   - no screenshots in the agent's act-and-observe loop;
   - no Google identity spoofing;
   - publish to comex-9 only when asked.
7. **UI rules (from the user):**
   - graphite tokens in `src/index.css`; colour only for state;
   - no gradients or glows (the amber agent-shield edge is the one exception);
   - rectangular cards, hairline borders, one quiet cue per state;
   - status text that names the concrete step;
   - `prefers-reduced-motion` honoured;
   - `SwarmOrbit` stays the default animation and `SwarmStage` stays untouched as the optional scene;
   - visuals reviewed in headless Chrome with mocked streams (`scripts/ui_preview.py`), never on the user's screen.

## 1. Where things are today (code map used by this plan)

| Area | Where | Notes |
|---|---|---|
| Agent loop | `agent_service.py: _execute_agent_loop_impl` (about 900 lines, lines 2169–3080) | prompt assembly, the tool loop (calls run in sequence at line 2941), finish, reflection |
| Tool builder | `agent_service.py: _build_browser_tools` (1384) | typed tools plus `run_browser_harness` (unsandboxed, pool of 8 daemons, `goto_fast` prelude) |
| Model client | `agent_service.py: _make_llm` (73) | `ChatOpenAI`; no streaming, no priority, 1 retry |
| Single-agent stream | `POST /agent/run/stream` (3404) | SSE events: `perception`, `thinking`, `step`, `step_done`, `completed`, `done`, `helper_*`, `tab_switched` |
| Multi pipeline | `services/orchestrator.py` and `/agent/orchestrate/stream` (4126) | plan, workers, barrier, synthesis, follow-up |
| Helpers | `agent_service.py: HelperAgentManager` (3755), `_build_delegation_tools` (3970) | blocking `wait`, thin brief |
| Pre-read pages | `agent_service.py: _prefetch_pages` (2089) | 8 s per page, CAPTCHA detection |
| Tool service | `services/tool_service.py: ComexToolService` | ops `navigate`, `extract`, `read_table`, `evaluate`, `page_script`, `wait_for`, `tab_target`, `cdp`…; permissions via `DEFAULT_PERMITTED_OPERATIONS` |
| Leases and tabs | `nervous/action_policy.py`, `services/tab_provisioning.py: open_agent_tab`, Electron `tabs-open-agent` (`electron/main.js` 1283) | |
| Chat store | `services/chat_store.py` (SQLite `~/.comex/chats.db`: groups, conversations, messages, group_tabs, outcomes) | |
| Turn recording | `services/conversation.py: TurnRecorder`, `conversation_brief`, `pick_result_tab` | |
| Entity keys | `graph/entity_resolution.py: canonical_key` | |
| Learned adapters | `graph/adapter_compiler.py`, `graph/adapter_runner.py` (Kùzu `SiteAdapter`), fast path at the start of the loop (2420) | |
| Checks | `services/program_checks.py` | storage-agnostic |
| UI | `src/components/Chat/ChatDrawer.jsx` (1684 lines; `RunPanel`, `runMultiAgent`, `runSingleAgent`, `renderMessage`, approval), `LiveStage.jsx` (`SwarmOrbit`, `SwarmStage`, `ShimmerLabel`, `OrbitMark`), `TabStrip.jsx` (agent badges), `orchestratorClient.js` | |
| Tests | `tests/` (69 files, pytest; real-Chrome fixtures in `tests/fixtures/browser`), `electron/*.test.mjs`, `src/shell/omnibox.test.mjs` | |
| Benchmarks | `benchmarks/hybrid_scenarios.py`, `isolated_stack.py`, `benchmark_research_paths.py`, `programs_report.py` | |

**Known gaps this plan must close:**
- the 60 s deadline mystery in the EtherCalc run;
- harness navigations are not recorded;
- empty final replies;
- direct actions open a new tab;
- no `backgroundThrottling` setting on agent views.

## 2. Target module layout

New modules keep `agent_service.py` from growing further. Dependencies point downward only.

```
services/conductor/
  __init__.py
  protocol.py        event names and payload builders (protocol version 2), shared by backend and tests
  dispatch.py        Dispatch / Branch / Deliverable models (pydantic) and validators
  workspace.py       WorkspaceStore (SQLite, in chats.db), WorkspaceWriter (single-writer actor), entity keys, coverage
  evidence.py        text normalisation, quote check, value parsing (Indian number format, currencies, ratings, dates)
  digest.py          compact, deterministic workspace digest for the conductor; workspace_read details
  milestones.py      milestone rules, and await_milestone (asyncio.Condition, no model calls)
  runtime.py         ConductorRun: owns branches, the schedulers, workspace, milestones; start/stop/cancel; done payload
  tools.py           conductor tools: dispatch, await_milestone, workspace_read, stop_branch, continue_helper, ask_user
  turn0.py           request-shape extraction (no model), privacy class, plan-cache lookup, speculative reads
  lanes/
    direct.py        L0: OpenAlex, arXiv, Crossref, Wikipedia, Sheets CSV; WebMCP later
    scan.py          L1: reader tabs, wait_readable, extraction tiers, evidence, upserts
    extract_t0.py    structured-data JS (JSON-LD, microdata, OpenGraph, tables) and the schema.org→field map
    extract_t1.py    learned site extractors: run, validate, promote/demote
    extract_t2.py    batched quarantined model extraction (no tools, JSON schema output)
    helpers.py       L2: HelperAgentManager moved here and extended (brief contract, rows contract, statuses)
  schedulers/
    browser.py       reader-tab pool, global and per-site caps, priorities, preemption of speculative work
    model_gate.py    model-call slots: priority classes, concurrency cap, retry with jitter, fallback model, breaker
  learning.py        plan cache, search-URL templates, orchestration statistics
services/agent_tabs.py  lease + open + register + release for any agent tab (factored out of MultiAgentOrchestrator)
```

UI:

```
src/agents/conductorClient.js     stream client for /agent/conductor/stream (IPC stream like the single agent)
src/agents/runReducer.js          pure reducer: protocol-2 events → run state (testable with node --test)
src/agents/runReducer.test.mjs
src/components/Chat/run/TeamPanel.jsx      lead, readers and helpers; replaces RunPanel for conductor runs
src/components/Chat/run/PlanLine.jsx       one-line plan summary after dispatch
src/components/Chat/run/WorkspaceTable.jsx live, sortable results table with sources
src/components/Chat/run/EvidencePopover.jsx quote, page and lane for one value
src/components/Chat/run/CoverageFooter.jsx counts, what is missing, conflicts
src/components/Chat/run/ApprovalCard.jsx   approval v2
src/components/Chat/run/run.css
src/components/Chat/ModeControl.jsx        Auto / Solo / Team (replaces the Single/Multi switch for conductor runs)
src/components/Memory/SiteTools.jsx        learned site tools and cached plans (Memory section)
```

## 3. Contracts (written and tested first, in phase 2)

### 3.1 Dispatch (the conductor's plan)

```python
class Deliverable(BaseModel):
    kind: Literal["answer", "table", "action", "edit"]
    fields: list[str] = []            # e.g. ["name", "price", "rating", "reviews", "link"]
    count: int | None = None          # "top 5"

class Branch(BaseModel):
    id: str                           # [a-z0-9_]{1,32}
    kind: Literal["self", "direct", "scan", "helper"]
    targets: list[str] = []           # scan/direct: URLs or {"query": ..., "site": ...} strings
    task: str | None = None           # helper/self: what to do
    depends_on: list[str] = []
    then: ItemScan | None = None      # pipelining: item scan of top_k rows per source
    role: Literal["research", "action"] = "research"   # helpers only
    budget: Budget | None = None      # steps / seconds
    adopt: str | None = None          # id of a speculative branch already running

class DoneWhen(BaseModel):
    verified_items: int | None = None
    fields: list[str] = []
    min_sources: int = 1

class Dispatch(BaseModel):
    goal: str
    deliverable: Deliverable
    branches: list[Branch]
    done_when: DoneWhen
```

**Validators** (`dispatch.py`). Each returns warnings that are shown to the conductor in the tool result.

| ID | Rule |
|---|---|
| V1 | Branch ids are unique; `depends_on` names existing branches; no cycles (reuse `validate_dependency_graph`). |
| V2 | **Spurious parallelism:** branches with the same normalised target are merged. A helper whose task only reads given URLs becomes a scan. |
| V3 | **Dependent chains:** for `action` or `edit` deliverables, exactly one branch acts. Edits in the user's tab must be `self`. Action helpers cannot be split. |
| V4 | Caps: at most 40 scan targets per dispatch, 4 running helpers, 12 branches. |
| V5 | A `self` branch is required when the deliverable refers to the user's tab ("here", "this page"; detected in turn 0). |
| V6 | `adopt` must name a live speculative branch with compatible targets. Speculative branches that are not adopted are cancelled. |

### 3.2 Workspace (SQLite, in `chats.db`; schema version stored in a `schema_meta` table, with migrations)

```sql
CREATE TABLE ws_runs(run_id TEXT PRIMARY KEY, conversation_id TEXT, group_id TEXT, created_at REAL, mode TEXT,
  goal TEXT, deliverable_json TEXT, done_when_json TEXT, plan_json TEXT, status TEXT, timings_json TEXT);
CREATE TABLE ws_items(item_id TEXT PRIMARY KEY, run_id TEXT, conversation_id TEXT, entity_key TEXT, kind TEXT,
  display_name TEXT, created_at REAL, UNIQUE(run_id, entity_key));
CREATE TABLE ws_values(value_id TEXT PRIMARY KEY, item_id TEXT, field TEXT, value_json TEXT, unit TEXT, quote TEXT,
  source_url TEXT, evidence_kind TEXT,           -- text | structured | api | user
  verified INTEGER, lane TEXT, branch_id TEXT, step INTEGER, fetched_at REAL, superseded INTEGER DEFAULT 0,
  UNIQUE(item_id, field, source_url));
CREATE TABLE ws_dupes(item_a TEXT, item_b TEXT, score REAL, PRIMARY KEY(item_a, item_b));
CREATE TABLE ws_branches(branch_id TEXT, run_id TEXT, kind TEXT, label TEXT, targets_json TEXT, status TEXT,
  progress_json TEXT, stop_reason TEXT, tab_ids_json TEXT, started_at REAL, ended_at REAL, error TEXT,
  speculative INTEGER DEFAULT 0, PRIMARY KEY(run_id, branch_id));
CREATE TABLE ws_events(run_id TEXT, seq INTEGER, ts REAL, type TEXT, payload_json TEXT, PRIMARY KEY(run_id, seq));
CREATE TABLE plan_cache(id TEXT PRIMARY KEY, shape_key TEXT, shape_json TEXT, plan_json TEXT, uses INTEGER,
  wins INTEGER, fails INTEGER, last_used REAL, created_from_run TEXT);
CREATE TABLE site_tools(id TEXT PRIMARY KEY, site TEXT, page_kind TEXT, kind TEXT, spec TEXT, fields_json TEXT,
  status TEXT, success_count INTEGER, failure_count INTEGER, checks_json TEXT, created_from_run TEXT,
  created_at REAL, updated_at REAL);
CREATE TABLE orchestration_stats(run_id TEXT PRIMARY KEY, task_type TEXT, plan_shape TEXT, critical_steps INTEGER,
  wall_ms REAL, ttfr_ms REAL, model_calls INTEGER, quality_json TEXT, created_at REAL);
```

**Rules:**
- **One writer per run.** `WorkspaceWriter` is an asyncio queue drained by one task, so writes stay ordered.
- **Idempotent upserts** on `(item_id, field, source_url)`.
- `ws_events` is capped at 2,000 rows per run.
- The workspace lives in SQLite, not Kùzu, because of the Kùzu replay crash bug and because this is hot-path data.

**Entity keys** (`workspace.py`):
- strong ids first: ASIN (`/dp/…`), Flipkart `pid`, DOI, arXiv id, ISBN, model number pattern;
- otherwise `canonical_key(domain, normalized_name)`.
- Items on different sites merge only on a strong id. A fuzzy name match only records `ws_dupes`.

### 3.3 Evidence (`evidence.py`)

- **Normalisation:** NFKC, zero-width characters removed, whitespace collapsed, quotes and dashes unified, case-folded
  only for comparison.
- **Verified** means: the quote is a substring of the normalised page text that this lane captured, **and** the value
  parses from the quote.
- **Parsers:**
  - Indian and Western grouping (`1,29,999`, `129,999`);
  - currency marks (₹, Rs., INR, $, USD);
  - ratings (`4.3 out of 5`, `4.3★`);
  - counts (`12,345 ratings`, `1.2k`);
  - dates (ISO, `13 Oct 2026`, `Oct 13, 2026`);
  - a range ("₹999 – ₹1,299") counts only for fields that allow ranges.
- **Structured values (T0):**
  - `structured` evidence counts as verified if the value also appears in the visible text;
  - otherwise it is kept as **metadata only**, shown with a marker and never used for a decisive comparison by itself.
- **Unverified values** are stored but shown as "not shown". The verdict never uses them.

### 3.4 Event protocol v2 (SSE on `/agent/conductor/stream`)

Every event carries `{protocol: 2, run_id, seq, ts}`.

| Event | Payload (main fields) | Sent when |
|---|---|---|
| `run_started` | `conversation_id, mode, team_mode` | stream start |
| `speculation` | `branch_id, targets, state: started\|adopted\|dropped` | turn 0 |
| `plan` | `goal, deliverable, branches[{id, kind, label, targets_count}], warnings[]` | dispatch accepted |
| `lead_step` | `label` | conductor tool steps (replaces `step` for the lead) |
| `branch` | `id, kind, status (queued\|running\|complete\|partial\|blocked\|failed\|cancelled), label, progress {done,total}, tab_ids, stop_reason, error` | every branch change |
| `rows` | `items[{item_id, display_name, values{field: {value, verified, source_url, quote_short, lane, kind}}}], dupes[]` | batched, at most every 250 ms |
| `coverage` | `items, values_verified, values_total, not_shown, sources, conflicts[]` | with `rows` |
| `milestone` | `kind: sufficient\|branch_blocked\|all_done\|user\|deadline\|stall, digest_chars` | each wake-up |
| `approval_required` | `approval_id, question, action_summary, tab_id, stop_point` | `ask_user` |
| `answer_delta` | `text` | the verdict streaming |
| `answer_reset` | | streamed text turned out to be a tool turn |
| `done` | `success, stopped, verdict, workspace_snapshot, team_summary, critical_path, durations` | end |

- The UI reducer ignores events from an older `run_id` once a newer run has started.
- The backend drops events from branches of a finished run.

### 3.5 Branch lifecycle

```
queued → running → complete | partial | blocked | failed
               ↘ cancelled  (stop, tab closed, run ended, not adopted)
```

- Every branch reaches a terminal state, even when its tab closes or the backend stops. On restart, any non-terminal
  branch is closed as `failed: "backend restarted"`.
- `partial` and `blocked` carry `stop_reason` and `where` (URL plus the step label).

### 3.6 Milestones (`milestones.py`)

The conductor is woken once per milestone. Events in between are merged into the next digest.

| Milestone | Condition |
|---|---|
| `sufficient` | `done_when` met with VERIFIED values and `min_sources` |
| `branch_blocked` | a branch is blocked or failed and no automatic fallback remains (fallbacks: another search route, one retry) |
| `all_done` | every branch terminal |
| `user` | a user message or an approval answer arrived |
| `deadline` | run deadline minus 15 s |
| `stall` | branches running but no new verified value for 20 s |

### 3.7 Invariants (each one gets a test)

| ID | Invariant |
|---|---|
| I1 | No model call is made while the conductor waits for a milestone. |
| I2 | Every value shown as a fact is VERIFIED; anything else displays as "not shown" or "metadata only". |
| I3 | Reader tabs cannot click, type, press keys, use the pointer, run page scripts or the harness (permission set "reader"). |
| I4 | Global and per-site tab caps hold under any burst. |
| I5 | No speculation for personal or portal tasks, and no conversation data in any speculative URL. |
| I6 | Stop ends all branches within 2 s and releases every lease (no leaked leases). |
| I7 | Events of a finished run never reach the UI or another conversation. |
| I8 | Workspace writes are idempotent; replaying a batch changes nothing. |
| I9 | Every branch ends in a terminal state. |
| I10 | The user's tab is touched only by the lead, and only for a `self` branch. |
| I11 | Consequential actions not spelled out by the user go through `ask_user`; stop points at sign-in and payment hold. |
| I12 | An empty final reply is never shown; a report built from the steps replaces it. |

## 4. Phases

Each phase lists its tasks, tests, live checks and exit criteria. Sizes are S, M or L. Phases are sequential except
where noted.

### P0 Measure before building (S; needs go-ahead for live calls)

1. `benchmarks/router_latency_probe.py` (from the prepared probe). It measures:
   - the trivial-call floor;
   - prompt sizes of 2k, 8k, 20k and 40k tokens;
   - a repeated identical prefix (look for `cached_tokens` in usage);
   - 1, 4 and 8 concurrent calls;
   - time to first token when streaming;
   - whether tool-call arguments stream in pieces;
   - `tool_choice` and allowed-function support.

   Each 5 times. Plain variant against `-medium` and `-low`.
2. **Background throttling experiment.**
   - A test-only switch `COMEX_AGENT_BG_THROTTLE=0|1` in `createTabView`.
   - In the isolated Electron, time to readable for a hidden agent tab on 3 real sites, with and without throttling.
3. **Baselines on the six task types** (proposal section 4), 5 trials each:
   - arm A: today's single agent;
   - arm B: today's Multi pipeline.
4. Report `benchmarks/conductor/p0_report.md`. It sets `COMEX_MODEL_CONCURRENCY`, the scan width, and whether
   tiering, streaming and early dispatch are possible.

**Exit:** every number in the report has raw files behind it.

### P1 Stop the bleeding (M; fixes for today's failures, ships without the switch)

1. **Direct actions run in the user's tab.**
   - In `/agent/orchestrate/stream`, a planner result of `direct_action` runs `execute_agent_loop` pinned to `ui_tab_id`
     (the same pinning as the single agent), not `create_action_run` in a new tab.
   - Test: an action request in Multi mode never opens an agent tab.
2. **Follow-ups that refer to the current tab** ("here", "this", "that sheet", "it") go to the single agent in Multi
   mode as well (`ChatDrawer.handleSend`).
   - Test: reducer and routing unit tests.
3. **Empty final reply.** In the loop, `empty_final_answer` becomes "how far I got":
   - last page;
   - steps done;
   - last error;
   - what is left.

   Test: a fake LLM that returns empty twice.
4. **Record harness navigations.**
   - The `_HARNESS_HELPERS` prelude wraps `goto_url` and `goto_fast` to print `\x1eCOMEX_NAV <url>` markers.
   - The tool strips the markers from the output and records the URLs into `trace_entry["args"]["urls"]`.
   - `make_worker_task_fn` sources read them.
   - The step label becomes "Opening {site}" or "Working on {site}".
   - Test: a harness call that navigates twice gives two sources.
5. **Budgets by depth.**
   - The raised caps (80 calls / 600 s / 900 s / 1200 s / 120 s grace) apply only when `_DEPTH_RE` matches;
   - quick requests get the earlier defaults (10 / 90 s / 180 s / 25 calls / 300 s / 8 s).
   - Test: both paths.
6. **Find the 60 s deadline.** Reproduce the EtherCalc stop: a direct action that runs more than 60 s in the isolated
   stack. Fix the cause and add a regression test.
7. **`backgroundThrottling: false` for agent views**, if P0 showed a gain. Test in the Electron JS tests.

**Live checks:**
- "put it here" in Multi mode edits the open sheet;
- a harness research run lists its sources;
- an empty reply case shows a progress report.

**Exit:** all three live checks pass, and the full suite is green.

### P2 Foundations (L)

1. **Characterisation tests for the loop** before any refactor: prompt assembly, the tool loop, finish, the wrap-up
   paths, helper shutdown. Snapshots of the messages built for fixed inputs.
2. **Behaviour-preserving refactor of `_execute_agent_loop_impl`** into helpers: `build_prompt()`, `run_tool_call()`,
   `finish_run()`, `final_turn_without_tools()`. Same tests, same output.
3. **`schedulers/model_gate.py`:**
   - `async with model_slot("lead"|"helper"|"extract"|"speculative"|"background")`;
   - priority heap;
   - cap from P0;
   - retry with jitter on 429, 503 and timeouts;
   - `COMEX_FALLBACK_MODEL`;
   - a breaker (3 failures → 60 s pause for that model).

   Every model call site is wrapped: the loop, the final turn, the gate, planner and synthesis, reflection,
   compaction, adapter compiler.

   Tests: priority order, cap, retry, fallback, breaker.
4. **`workspace.py` + `evidence.py` + `digest.py`** with the full unit suite:
   - parsers;
   - quote check;
   - idempotent upserts;
   - entity keys (strong id, fuzzy dupes);
   - coverage;
   - a digest that stays under 4k characters for 200 items.
5. **`protocol.py`, plus `src/agents/runReducer.js` with `runReducer.test.mjs`** covering every event and the I7
   stale-run rule.
6. **Endpoint skeleton:**
   - `POST /agent/conductor/stream` (trusted UI only, same checks as `/agent/run/stream`);
   - `POST /agent/conductor/stop`;
   - `GET /agent/workspace/{conversation_id}`.

   The skeleton runs the current single-agent loop and emits protocol-2 events around it. That gives a measured
   parity baseline.
7. **Switch plumbing:**
   - `COMEX_ORCHESTRATION`;
   - the UI setting;
   - `conductorClient.js` (IPC stream like the single agent's `agent-stream-start`).

**Exit:**
- characterisation tests unchanged after the refactor;
- the conductor endpoint gives the same answers as `/agent/run/stream` on the hybrid scenarios (parity run, 3 trials).

### P3 Data plane I: scan lane (L). After P3 the simple baseline (arm C) exists.

1. **`services/agent_tabs.py`.** Lease + `open_agent_tab` + target register + release, factored out of
   `MultiAgentOrchestrator._worker_wrapper`, with an added `role` (`reader | helper | action`). The orchestrator now
   uses it; its existing tests stay green.
2. **Electron:**
   - `tabs-open-agent` accepts `role`;
   - reader tabs never activate;
   - they sit in a collapsed sub-run "Readers" of the chat's group;
   - `tabs-set-agent-status` shows the role.

   Tests in `electron/tab_manager.test.mjs` (role, collapsed, never active).
3. **Reader permission set (I3)** in `create_tool_execution_context`: `{navigate, extract, read_table, evaluate,
   wait_for, observe}`. A test proves click, type, keys, pointer, page_script, harness and cdp are refused.
4. **`ComexToolService.wait_readable(min_chars, quiet_ms, limit_s)`.** Server-side `goto_fast`: navigate, then poll
   `readyState` and the text length until stable. Tests on the fixtures, including slow, lazy and SPA pages.
5. **`schedulers/browser.py`:**
   - global cap (adaptive to RAM: about 6 at 8 GB, 10 at 16 GB or more; `COMEX_SCAN_MAX_TABS` overrides);
   - per-site cap of 2, with 300–800 ms jitter between requests to one site;
   - priority classes;
   - speculative work pre-empted when critical work is waiting;
   - warm reader tabs reused (navigate in place);
   - release at run end, except tabs cited in the answer.

   Tests: caps under a burst of 50, pre-emption, reuse, release (I4, I6).
6. **`lanes/extract_t0.py`:**
   - the structured-data JS (JSON-LD including `@graph`, microdata, OpenGraph, `<table>`);
   - the schema.org mapping: Product / Offer / AggregateRating / ScholarlyArticle / Event / Book;
   - the "also in visible text" check.

   Fixtures: shop item with JSON-LD, shop item without, paper page, stale JSON-LD price (metadata only).
7. **`lanes/extract_t2.py`:**
   - batches of 12k characters and at most 4 pages per call;
   - fixed system prefix;
   - pages wrapped as untrusted data with page ids;
   - JSON output `[{page_id, items:[{name, fields:{f:{value, quote}}}]}]`;
   - no tools;
   - robust parsing; priority class `extract`.

   Tests with a fake LLM:
   - hallucinated quotes are rejected (I2);
   - an injected instruction in a page is ignored (no tool path exists);
   - malformed JSON is handled.
8. **`lanes/scan.py`:**
   - target resolution (URL, or `{query, site}` through site search templates, or a search engine);
   - CAPTCHA, 403 and 429 fallback to DuckDuckGo HTML, then the site's own search (once);
   - T0, then T2 when needed, with the direct-text bypass (all pages ≤ 12k characters total: hand the text to the
     caller, no T2 call);
   - evidence;
   - upserts;
   - `branch` and `rows` events.
9. **A `scan(targets, fields, depth)` tool for the current single agent**, behind the switch. This is arm C.
10. **UI:** `WorkspaceTable` v1 (live rows, sources, "not shown") and the readers line in the current run panel (see section 5).

**Live checks:**
- scan of Amazon, Flipkart and Croma search pages for one product query: at least 3 items per site with a verified
  price where the site shows one;
- a CAPTCHA fallback observed or forced with a fixture;
- no reader tab ever activated.

**Benchmark checkpoint:** arm C against A and B on the compare and papers tasks (3 trials).

**Exit:** the live checks pass, and the arm C report is written.

### P4 Control plane: the conductor (L)

1. **`conductor/runtime.py` (`ConductorRun`):**
   - creates the `ws_runs` row;
   - owns the schedulers, branches and milestones;
   - stop and cancel (I6);
   - the done payload (workspace snapshot, team summary, critical-path timeline).
2. **`conductor/tools.py`:**
   - `dispatch(plan, wait=true)`: validate (V1–V6), start the branches, then by default wait for the first milestone
     and return the digest, so a dispatch plus a verdict is 2 model calls;
   - `await_milestone(timeout_s)`;
   - `workspace_read(item_ids | query, fields)`;
   - `stop_branch(id)`.

   Dispatch-first: `tool_choice` set to `dispatch` on the first turn if P0 showed support; otherwise the prompt rule
   plus a runtime check that turns a first non-dispatch call into an implicit `self` branch.
3. **The conductor loop** = the refactored agent loop with `conductor=ConductorRun`:
   - conductor tools plus the existing tools;
   - a stable `CONDUCTOR_PROMPT` appended after `SYSTEM_PROMPT`;
   - the effort rules from the proposal (3.3).
4. **`milestones.py`** wired to workspace and branch updates.

   Tests:
   - I1 (a counting fake LLM during waits);
   - each milestone kind;
   - coalescing (50 row batches give one wake-up).
5. **Serial-collapse detector.** After 3 navigations in a row to different URLs with no dispatch or scan, the next
   tool result carries the hint, and the stat is logged.
6. **Streamed verdict.**
   - The final turn uses `astream`; content deltas become `answer_delta`;
   - if tool-call chunks appear, `answer_reset` and a normal tool turn follow;
   - the verdict prompt asks for a short recommendation, conflicts and what is missing, because the table is drawn by
     the UI.
7. **Done payload stored** in the chat message meta, so the table and team are restored on reopen.
8. **UI:** `TeamPanel`, `PlanLine`, `ModeControl` (Auto/Solo/Team), the streamed verdict, `CoverageFooter`.

**Live checks:**
- compare 3 shops: two conductor model calls in the timeline;
- a quick lookup: dispatch with one `self` branch;
- stop during scanning releases every lease within 2 s.

**Benchmark checkpoint:** D without the later pieces, against A, B and C.

**Exit:** the live checks pass; I1, I6, I7 and I9 tests pass.

### P5 Helpers v2 and approval (M–L)

1. **Move `HelperAgentManager` to `lanes/helpers.py`**, with the old import path kept until P10.
2. **Brief contract** (one builder; merges `build_worker_brief`, `build_helper_brief` and `ACTION_RULES`):
   - objective;
   - deliverable schema;
   - owned scope and what siblings own;
   - stop rule;
   - budget;
   - grounding rule.
3. **Pre-opened start.** The tab opens at its start URL. `_prefetch_pages` reads the first page before the helper's first model call.
4. **Rows contract.**
   - The helper's final reply contains a `===COMEX_ROWS=== … ===END_ROWS===` JSON block, following the existing
     `COMEX_EXTRACT` style.
   - It is parsed and checked against the page texts the helper actually read: a per-run page cache filled by its
     `extract` results and harness prints of page text.
   - Status `complete | partial | blocked | failed`, plus where it stopped. I12 applies to helpers too.
5. **Budgets follow the critical path.** When a helper is the last open branch, a `branch_blocked` or `stall`
   milestone lets the conductor extend or stop it.
6. **`ask_user(question, action_summary)`.**
   - `_pending_approvals` is generalised to `(run_id, approval_id)`;
   - `/agent/conductor/approve`;
   - `approval_required` event; times out as declined.
   - Read-only branches keep running while it waits.
   - Tests for I11.
7. **The rule for uploading user data to third-party sites** (for example writing to EtherCalc): needs `ask_user`
   unless the user spelled it out.
8. **UI:** helper rows (status, step, where stopped, open tab, stop) and `ApprovalCard` v2.

**Live checks:**
- interactive task on 2 sites (filters) with 2 helpers;
- an action helper stops at the sign-in page and says so;
- an approval round trip.

**Exit:** the live checks pass, I11 and I12 tests pass.

### P6 continue_helper and handoff (M)

1. **The loop accepts `initial_messages`**, to resume. The helper's messages are kept in memory for 10 minutes after it finishes.
2. **`continue_helper(id, instruction)`.** It resumes in the same tab, with a fresh lease for the same tab id. It is the
   only handoff; a tab switch never transfers authority.
3. **UI:** "Continue in this tab" on finished helper rows (it sends the instruction through the lead).

**Exit:** an action on a helper's result continues in its tab without searching again (live check).

### P7 Pipelining, direct sources, overlap inside a turn (M–L)

1. **Pipelining.** `then: item_scan(top_k)` enqueues item reads as each list row is verified. Extraction batches flush every 1–2 s or when full.
2. **Anytime answer.**
   - After `sufficient`, the verdict streams;
   - the remaining branches run for at most 10 s;
   - the table updates live;
   - a follow-up note is written only if a decisive value changes (one extra call, rare).
3. **`lanes/direct.py`:**
   - OpenAlex works search;
   - arXiv API;
   - Crossref;
   - Wikipedia REST;
   - Sheets CSV (reuse `SHEETS_CSV_JS`).

   Each returns rows with `api` evidence. Rate limits are respected; fixtures are recorded responses.
4. **Read-only tool calls in one model response run concurrently** (`asyncio.gather` over independent reads on
   different tabs); writes stay in sequence. Test: ordering is kept for writes.
5. **Early dispatch** of read-only navigations once a streamed URL argument is complete, only if P0 showed streamed arguments.
6. **UI:** "Updated after the answer" markers; a lane label per source (page, site data, API).

**Benchmark checkpoint:** deep papers task, D against D-without-pipelining.

### P8 Turn 0 and learning (L)

1. **`turn0.py`:**
   - request-shape extraction with no model (task type, named sites through a site-name map, fields per task type, counts);
   - privacy class (personal: "my …", portal domains, portal context in the conversation).
2. **Plan cache (`learning.py`):**
   - finished runs store `shape_key → plan`, with uses, wins and fails;
   - a confident match starts read-only branches at turn 0, marked `speculative`;
   - the conductor's dispatch adopts or cancels them (V6).

   Kill criterion tracked: hit rate and wrong-plan rate.
3. **Speculative first read** for public-information requests with no match: a recipe or search URL, low priority.
   Never for personal tasks (I5). Tests for I5 with a list of portal and personal prompts.
4. **Search-URL templates.**
   - Learned when an agent typed a query into a site's search and the URL then contained it (`{q}`);
   - probation, then active after 2 successful reuses, demoted after 3 failures.
5. **T1 site extractors (`extract_t1.py`):**
   - after 2 verified T2 extractions on the same site and page kind, a background job (priority `background`) asks the
     model for a read-only JS extractor that reproduces those rows from the DOM;
   - it is validated by running it in an isolated world (`Page.createIsolatedWorld`) on the same pages, with at least
     90 % of field values matching;
   - probation, then promotion and demotion as above;
   - it runs before T2 from then on.

   It reuses the check ideas from `program_checks.py`.
6. **The existing Kùzu fast-path adapters** are left as they are for the current paths. Conductor runs do not use the
   auto-answer fast path; its compiled adapters can seed T1 candidates (decided at P8 review).
7. **Orchestration statistics** written per run. A small report script groups them by task type.
8. **UI:**
   - "Started from a saved plan" in `PlanLine`;
   - Memory > Site tools (templates and extractors: site, kind, status, counts, last used, delete);
   - Memory > Plans (shape, uses, wins, delete).

**Exit:**
- plan cache and T1 work in live runs;
- I5 tests pass;
- kill-criterion metrics are being recorded.

### P9 Context engineering pass (M)

1. **Stable shared prefix.**
   - The system text is identical for the lead, helpers and extraction (each has its own fixed prefix);
   - volatile content (time, page block, recall, lessons, digest) moves to after the prefix;
   - deterministic JSON serialisation.
2. **One full tool list for the lead and helpers, gated at run time** ("not available in this role"). Allowed-function
   names are passed if the router supports them.
3. **Restorable compression.** When a context passes a threshold, old observations become handles (URL plus row ids),
   restorable through `workspace_read`.
4. **Recitation block** at the end of each wake-up: goal, deliverable, coverage, open branches.
5. **Cached-token share** recorded per call if the router reports it.

**Benchmark checkpoint:** D before and after the pass (latency per call, cached share).

### P10 Gate and rollout (M)

1. **Full series** (section 6): arms A, B, C and D, plus the ablations, 5 trials each on the six task types and the hybrid scenarios.
2. **Report** `benchmarks/conductor/report.md` and a decision against the pass rules and kill criteria.
3. **If it passes:**
   - Auto (conductor) becomes the default;
   - the Multi pipeline stays selectable for 2 weeks;
   - then `decompose_request_via_llm`, `synthesize_final_answer`, `_run_follow_up`, the straggler policy and
     `/agent/orchestrate*` (except approve) are removed in one commit, with the old tests deleted or rewritten.
4. **If it fails:** keep the switch at `v1`, write down the failing components, remove those with failed kill criteria,
   and re-run.

## 5. How the UI evolves

### 5.1 Principles

- One run card per answer, with the same rectangle, hairline and graphite tokens as today.
- Colour only for state: accent for focus, amber for running, green for done, red for failed.
- One quiet cue per state:
  - a single shimmering line for the current step;
  - finished steps as muted text;
  - no coloured lists.
- Status copy names the work:
  - "Reading amazon.in, flipkart.com and croma.com";
  - "2 of 3 sites read";
  - "Writing the answer";
  - never "Working…".
- `SwarmOrbit` stays the default animation: the lead core plus one dot per helper, and reader dots up to 8 ("+3"
  beyond). `SwarmStage` stays untouched as the optional scene.
- Reduced motion: the orbit is replaced by a static mark, and shimmer by plain text.
- Auto-scroll only on a new message, a branch joining, the first table row and the final answer. Never on step progress.

### 5.2 New and changed pieces

| Piece | What it shows | States |
|---|---|---|
| **ModeControl** (`ModeControl.jsx`) | segmented "Auto · Solo · Team" in the composer, replacing Single/Multi for conductor runs. Hints: "Comex decides when to read in parallel" · "One agent, in this tab" · "Parallel readers and helpers when they help" | radiogroup, arrow keys, persisted per chat |
| **TeamPanel** | header: orbit, headline, elapsed. Rows: **Lead** (current step), **Readers** ("Reading 3 sites · 2 done · 1 blocked: CAPTCHA, trying another route", expandable to per-page rows with open-tab), **Helpers** (task, one-line step, status, time, open tab, stop, continue) | planning → working → writing → done / partial / stopped / failed |
| **PlanLine** | one quiet line after dispatch: "Plan: read 3 shops, open 8 product pages, compare price, rating and reviews" (+ "started from a saved plan") | appears once |
| **WorkspaceTable** | appears with the first verified row. Columns = deliverable fields + Source; sortable (numbers sort numerically); each value links to its page; verified values plain; unverified "not shown" muted; "metadata only" with a small marker; conflicts "2 sources differ"; sticky header; internal scroll past 12 rows; copy as Markdown or CSV | filling (rows animate in once, no shimmer per cell) → complete → updated after the answer |
| **EvidencePopover** | on hover or focus of a value: the quote, the page title and link, the lane ("page text", "site data", "API"), the fetch time | accessible: focusable trigger, Esc closes |
| **Verdict** | streamed Markdown under the table; "Writing the answer" until the first words | streaming → done |
| **CoverageFooter** | "8 items · 31 of 32 values verified · 3 sites · 1 not shown" + disclosure "What is missing" + conflicts | |
| **ApprovalCard v2** | "Add Sony WH-1000XM5 (₹24,990, amazon.in) to your cart?"; what happens; where it stops (sign-in, payment); which tab; Approve / Decline; expiry | waiting → approved / declined / expired |
| **Partial and failed copy** | "Stopped at the sign-in page on flipkart.com: continue there yourself" · "amazon.in blocked the reader (CAPTCHA); used DuckDuckGo results instead" | |
| **Tab strip** | reader tabs in a collapsed "Readers" sub-run inside the chat's group, never activated; role badge (reader: open-book glyph; helper: bot glyph); hover card shows role and current step; uncited readers close when the answer is given, cited ones stay | |
| **Memory > Site tools / Plans** | lists with site, kind, status (probation, active, demoted), counts, last used, delete | empty state explains what gets learned |
| **Settings** | "Orchestration: Current / Conductor (preview)" during rollout; reader tab limit; "Show reader tabs" (on, collapsed by default) | |
| **Restore** | a reopened chat redraws the table, team summary and verdict from the stored done payload | |

### 5.3 Performance and accessibility

- `rows` events are applied once per animation frame.
- Table rows are memoised per item. No virtualisation below 200 rows.
- Table semantics with `aria-sort` and keyboard focus on cells.
- Live-region announcements only for the headline and the final answer.

### 5.4 Review method

- `scripts/ui_preview.py` gets new scenes from scripted protocol-2 streams: `team_working`, `table_filling`,
  `verdict_streaming`, `approval`, `partial_failure`, `restore`, each also with `--reduce`.
- Filmstrip contact sheets are checked against the taste skills' audit, copy and motion rules
  (`.agents/skills/redesign-existing-projects`, `minimalist-ui`) before each UI commit.

## 6. Evaluation (used at P3, P4, P7, P9 and P10)

- **Harness:** `benchmarks/conductor/` holds:
  - `tasks.yaml`: six task types, three prompts each, sites listed;
  - `run_arms.py`: arms A–D and ablations through switches;
  - `judge.py`;
  - `report.py`.
- **Fixtures** (deterministic, for exact scoring), added to `tests/fixtures/browser`:
  - shop list and item pages with and without JSON-LD;
  - stale JSON-LD;
  - paper list and abstract pages;
  - CAPTCHA, slow, lazy-load and pagination pages;
  - an injection page;
  - a sign-in wall.
- **Live sites** (realism): Amazon, Flipkart and Croma search; Google Scholar, OpenAlex and arXiv; Wikipedia; one
  booking site up to its stop point.
  - Live values change, so they are judged by **attribution**: the judge checks each claimed value against the page
    text snapshot that the run captured.
  - Structure is judged too: the right product, sites and fields.
- **Judge:**
  - a Mind2Web 2-style rubric (correct item, required fields present, every claim attributed to a quote on its cited page);
  - LLM-based, priority `background`;
  - 10 % hand-checked.
- **Metrics** (from `ws_events` and timelines):
  - wall time;
  - time to first row;
  - time to first words;
  - critical steps;
  - total model calls and tokens;
  - cached share;
  - fixture field-F1;
  - attribution precision;
  - "not shown" share;
  - dispatch errors (expected parallelism labelled per task beforehand);
  - failures and recoveries.
- **Arms:**
  - A: single agent today;
  - B: Multi pipeline today;
  - C: single agent + `scan`;
  - D: conductor;
  - D minus plan cache, minus T0/T1, minus pipelining, minus coalescing, minus streaming.
- **Pass and kill rules:** as written in the proposal (section 5). **If C ≈ D, ship C.**

## 7. Risk register

| Risk | Signal | Mitigation | Phase |
|---|---|---|---|
| Router throttles parallel calls | P0 concurrency curve | `model_gate` cap; T0/T1 keep scans model-free; direct-text bypass | P0, P2, P3 |
| Little structured data on major Indian shops | T0 coverage per site in P3 | T1 extractors, T2 fallback | P3, P8 |
| The model ignores dispatch-first | first-call type stats | `tool_choice`; runtime implicit `self`; prompt examples | P4 |
| Wrong cached plans | wrong-plan rate | conductor confirms; speculation read-only; kill at 10 % | P8 |
| Bot detection from parallel reads | CAPTCHA rate per site | per-site cap, jitter, search-engine routes, stop on CAPTCHA | P3 |
| Laptop memory and CPU | tab count, page-load times | adaptive cap, reuse warm tabs | P3 |
| Loop refactor regressions | characterisation tests | behaviour-preserving step with snapshots | P2 |
| Kùzu crashes on writes | crash logs | new hot data in SQLite; Kùzu writes only for existing memory | all |
| Injection through page text (unsandboxed harness accepted) | injection fixture results | quarantined T2, typed and verified rows, source tags, approval for actions | P3, P5 |
| Complexity creep | arm C ≈ D, ablations | delete components that fail their kill criteria | P10 |
| UI noise | review filmstrips | one cue per state; the rows animation once; reduced motion | every UI step |

## 8. Definition of done (for "v2 is implemented")

- [ ] P0–P10 exit criteria met, each with a phase report under `benchmarks/conductor/`.
- [ ] Invariants I1–I12 each covered by a passing test. Full suite, the Electron tests and `npx vite build` green.
- [ ] The gate passed and is written up with raw files. Components that failed their kill criteria are removed.
- [ ] Auto mode is the default. The Multi pipeline is retired (or kept with a written reason). Docs are updated:
      `CLAUDE.md` architecture section, and this plan marked done.
- [ ] Rollback: `COMEX_ORCHESTRATION=v1` still works until the pipeline is removed.

## 9. Decisions the user should make before P1 or P3

1. **Default mode after the gate:** Auto (recommended), or Team.
2. **Reader tabs:** visible in a collapsed group (recommended), or hidden until opened.
3. **Global reader-tab cap:** adaptive (recommended), or a fixed number.
4. **Fast model variant for T2 extraction,** if P0 shows a gain: yes or no.
5. **Existing Kùzu fast-path adapters:** keep as they are for current paths and only seed T1 (recommended), or retire.
6. **Uploading user data to third-party sites** (EtherCalc and similar) always needs approval: yes (recommended) or only when not spelled out.
7. **P0 live measurements and baseline series:** go-ahead and a time window.
