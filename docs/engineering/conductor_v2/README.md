# Conductor v2: handoff pack for the implementing agent

Read this file first, then the file for the phase you are working on.
- Design: `../conductor_orchestration_proposal_v2.md`. The user chose it; do not redesign it.
- Overview plan: `../conductor_v2_implementation_plan.md`.
- This folder holds the detailed, executable version.

| File | What it contains |
|---|---|
| `README.md` (this) | what you are building, hard rules, environment, code map, gotchas, glossary, workflow |
| `01_contracts.md` | every interface: flags, endpoint, dispatch schema, workspace DDL and API, evidence rules, digest, milestones, events, schedulers, extraction tiers, done payload |
| `02_backend_work_orders.md` | phases P0–P10, task by task: files, steps, code skeletons, tests, live checks, acceptance, commit message |
| `03_ui_work_orders.md` | UI tasks: components, reducer, props, copy, CSS, motion, accessibility, Electron and tab-strip changes, preview scenes |
| `04_prompts.md` | the exact prompt texts: conductor, T2 extraction, helper brief, rows contract, verdict rules, T1 learner |
| `05_evaluation.md` | benchmark harness, fixtures, tasks, arms, metrics, judge, report, gate rules |
| `06_checklists.md` | per-phase checklist, phase report template, definition of done |

---

## 1. What you are building

Comex is an Electron browser with a Python agent backend (FastAPI on 127.0.0.1:8000, CDP on 9222, React UI on 5173).
Agents work in visible browser tabs.

Today there are two orchestration paths:
- a **single agent** (`/agent/run/stream`) that can start helpers;
- a **Multi pipeline** (`/agent/orchestrate/stream`): plan, then workers, then wait for all, then synthesis.

Both are slow, because 95–99 % of run time is model calls in sequence (4–6 s each).

**Conductor v2** replaces both with one design that separates decisions from work:

- **Control plane: the conductor.** One agent per conversation, the existing agent loop extended with new tools.
  - Its first tool call is a structured `dispatch` plan.
  - It then sleeps, with no model calls, until a **milestone**: enough verified data, a branch blocked, all done, a
    user event, or a deadline.
  - It then writes a short streamed **verdict**.
  - A typical comparison costs 2 conductor model calls.
- **Data plane: the branches.** They do the browser work in parallel and mostly without the model:
  - **L0 direct:** APIs (OpenAlex, arXiv, Crossref, Wikipedia, Google Sheets CSV);
  - **L1 scan:** read-only "reader" tabs, with extraction in tiers:
    - T0: structured data in the page (JSON-LD, microdata, tables);
    - T1: learned site extractors;
    - T2: batched, tool-less model extraction;
  - **L2 helpers:** short agent loops, only for interactive work.
- **Workspace:** a per-conversation results table in SQLite. Every value carries a quote that **code** has checked
  against the page text; anything unchecked is "not shown". The UI renders the table live. The verdict is written from it.
- **Schedulers:**
  - browser: tab caps, per-site caps, priorities;
  - model calls: priorities, a concurrency cap, retry, fallback.
- **Learning:** cached plans start the next similar request before the first model call; site search templates and
  extractors are learned and promoted only after checks.

## 2. Hard rules

Breaking one of these is a stop-and-ask situation.

1. **Never touch the user's live app.**
   - Ports **5173 / 8000 / 9222** and their processes belong to the user. Do not kill, restart or send tasks to them.
   - Test only in the isolated stack (section 4).
   - The UI hard-codes `http://127.0.0.1:8000` in places. Before submitting any task through a test window, prove with
     a harmless request that it reaches the test backend.
2. **Never `kill -9` a backend.** Kùzu 0.11 corrupts full-text indexes after an unclean exit.
   - Stop backends with SIGINT, so the shutdown hook closes the graph store.
   - If a graph database was damaged, use `scripts/repair_graph_fts.py`.
3. **Secrets:**
   - never print, log, commit or publish values from `.env` (`ROUTER_API_KEY`, `COMEX_INTERNAL_APP_TOKEN`, `TYPESAFE_API_KEY`);
   - never send them to third parties;
   - tests must not need real keys.
4. **No live model calls or benchmark series without the user's go-ahead.** That covers the router at localhost:20128.
   Unit and integration tests use fake models.
5. **No screenshots in the agent's act-and-observe loop** (the user's rule). The `browser_screenshot` tool stays as it is.
6. **The harness stays unsandboxed with full CDP** (the user's decision). Do not add a sandbox or a CDP proxy for it.
   Recording harness steps is fine; restricting them is not.
7. **No Google identity spoofing**, no weakening of sign-in security.
8. **Git:**
   - work on a new branch `feature/conductor-v2` from `feature/browser-tab-manager`;
   - small commits;
   - **never push** (publishing to GitHub `comex-9` happens only when the user asks);
   - commit messages end with `Co-Authored-By: <your model> <noreply@anthropic.com>`.
9. **No claim without evidence.**
   - A phase report lists what was tested, how, and the raw result files.
   - Mocked tests are never called live verification.
   - If something was skipped, say so.
10. **The current behaviour keeps working until P10.**
    - `/agent/run/stream`, `/agent/orchestrate*` and the Single/Multi switch stay functional.
    - The conductor is reached only through its own endpoint and the UI setting.
11. **UI style** (the user's taste):
    - graphite tokens from `src/index.css`;
    - colour only for state (accent focus, amber `--status-run`, green `--status-ok`, red `--status-err`);
    - no gradients or glows;
    - rectangular cards, hairline borders, one quiet cue per state;
    - status copy names the concrete step;
    - `prefers-reduced-motion` honoured;
    - `SwarmOrbit` stays the default animation and `SwarmStage` stays untouched;
    - review UI in headless Chrome with mocked streams (`scripts/ui_preview.py`), never on the user's screen.

## 3. Workflow per task

1. Read the task in the work-order file, and the contracts it references.
2. Write the tests first, where the work order lists them, and watch them fail.
3. Implement the smallest change that passes. Match the surrounding code style (comments explain why, not what).
4. Run:
   - the touched test files;
   - then the full suite (`.venv/bin/pytest -q`, about 4–6 min);
   - `npm run test:electron`;
   - `node --test src/**/*.test.mjs`;
   - `npx vite build`.
5. Live check in the isolated stack, if the task lists one.
6. Commit with the work order's message. Tick the checklist in `06_checklists.md`.
7. At the end of each phase, write `benchmarks/conductor/reports/P<n>.md` from the template in `06_checklists.md`.

## 4. Environment

```bash
# Repository
cd "/Users/pranavkumarn/Documents/Comex Good Versions/Comex copy 19 - Cursor Multi - 2 copy 2"
git checkout -b feature/conductor-v2

# Python (always the venv)
.venv/bin/python -V
.venv/bin/pytest -q                                   # full suite (pytest.ini: asyncio_mode=auto, pythonpath=.)
.venv/bin/pytest -q tests/test_conductor_workspace.py # one file

# JavaScript
npm run test:electron                                 # node --test electron/*.test.mjs
node --test src/agents/runReducer.test.mjs src/shell/omnibox.test.mjs
npx vite build
```

**Isolated live stack.** Use your own temp folder `T=$(mktemp -d)`; never the user's ports.

```bash
# Vite
VITE_COMEX_AGENT_URL=http://127.0.0.1:8011 npx vite --port 5174 --strictPort
# Backend
COMEX_UI_ORIGIN=localhost:5174 PORT=8011 CDP_URL=http://127.0.0.1:9333 \
  COMEX_CHAT_DB_PATH=$T/chats.db GRAPH_DB_PATH=$T/graph/graph.db .venv/bin/python agent_service.py
# Electron
COMEX_CDP_PORT=9333 COMEX_USER_DATA=$T/userdata COMEX_AGENT_URL=http://127.0.0.1:8011 \
  COMEX_RENDERER_URL=http://localhost:5174 COMEX_BENCH_WINDOW=1 VISUAL_CURSOR_ENABLED=false COMEX_TEST_HOOKS=1 \
  ./node_modules/.bin/electron .
```

- Drive the test window with Playwright: `connect_over_cdp("http://127.0.0.1:9333")`.
- Match pages to tabs by CDP target id (`nexusNative.tabs.getTabInfo`), never by URL.
- CDP key presses do not reach Electron's `before-input-event`; use `nexusNative.browser.testSendKey` for shortcuts.
- Use unique `taskId`s.
- Stop the stack with SIGINT, in reverse order.
- The isolated backend still calls the real model router. Live checks therefore need the user's go-ahead (rule 4).

**Headless Chrome tests:** `tests/browser_lab.py: BrowserLab` serves `tests/fixtures/browser/` over HTTP and starts a
headless Chrome. See `tests/test_page_tools_service.py` for how a `ComexToolService` is pointed at a lab page.

**Fake models in tests:** patch `agent_service.ChatOpenAI` with a class that has `bind_tools(tools) -> self` and
`async ainvoke(messages) -> AIMessage`, as in `tests/test_conversation_groups.py:166`. P2 adds `tests/fakes.py` with a
reusable `ScriptedLLM` (with `astream`) and `FakeToolService`; use those from then on.

## 5. Code map (verified 2026-10-13 against this folder)

| Thing | Location | Notes for you |
|---|---|---|
| Model client | `agent_service.py:73 _make_llm()` | `ChatOpenAI(model=MODEL_NAME, base_url=OPENAI_BASE_URL, timeout=60, max_retries=1)`. Every model call site will go through `model_gate` (P2). |
| Agent loop | `agent_service.py:2169 _execute_agent_loop_impl(...)`, wrapped by `execute_agent_loop` (3084) | about 900 lines. Prompt built at about 2690 (`prompt_messages`); tool loop at 2941 (calls run in sequence); final turn `_final_turn_without_tools`; `_wrap_up_reason` 2814; empty-reply nudge about 2880. P2 refactors it with characterisation tests first. |
| Fast-path adapters | `agent_service.py:2420`, `graph/adapter_runner.py`, `graph/adapter_compiler.py` | an old Kùzu "SiteAdapter" fast path that can answer a whole task. Conductor runs must not use it (P4 passes a flag to skip it). |
| Tool builder | `agent_service.py:1384 _build_browser_tools(...)`, profile `"research"` / `"full"` | `run_browser_harness` (about 1997): a pool of 8 harness daemons (`_HARNESS_SLOTS`) and the `_HARNESS_HELPERS` prelude with `goto_fast`. |
| Pre-read pages | `agent_service.py:2089 _prefetch_pages(svc, ctx, urls, emit, start_url)` | navigate, `wait_for idle`, `extract`; CAPTCHA regex; 8 s per page. Reuse its logic in scan. |
| Tool service | `services/tool_service.py: ComexToolService` | `navigate(ctx,url)`, `extract(ctx,selector=None,max_chars=8000)` (data: `url,title,text,links[{text,href}],truncated,length`), `evaluate(ctx,expr,max_chars,timeout_ms)` (**engine-enforced side-effect-free**), `page_script` (may change the page), `read_table`, `wait_for(ctx,condition,timeout_ms)`, `tab_target`, `cdp`. All return `ToolResult(success,data,error_code,error_message,...)`. |
| Tool contexts | `services/tool_service.py: create_tool_execution_context(*, task_id, run_id, target_tab, worker_id, worker_token, trusted_server_context, timeout_seconds, cancellation_event, permitted_operations, metadata, lease_registry, context_authority, agent_id)` | `permitted_operations` gives the reader profile (P3). |
| Leases | `nervous/action_policy.py: get_lease_registry().acquire_lease(worker_id, tab_id, ttl_seconds, trusted_issuer=True)`, `revoke_lease`, `get_target_registry().register_tab_target(tab_id, target_id, ws)` | see `MultiAgentOrchestrator._worker_wrapper` (`services/orchestrator.py` about 905–1045) for the full open, use, release sequence. |
| Agent tabs | `services/tab_provisioning.py: open_agent_tab(tab_id, url, label, cdp_base_url, group_id=None) -> (target_id, ws)`, `set_agent_tab_status`, `describe_tab`, `bring_tab_to_front` | calls `window.nexusNative.tabs.openAgentTab(...)` inside the UI through CDP. |
| Electron agent tab IPC | `electron/main.js:1283 tabs-open-agent`, `1330 tabs-set-agent-status`, `1466 agent-stream-start` (posts to `${AGENT_URL}/agent/run/stream` with `X-Comex-Internal-Token`), `cleanAgentPayload` | `createTabView` (186) has no `backgroundThrottling` setting. |
| Tab model | `electron/tab_manager.js: createTab({url, groupId, kind, id, title, agent, activate})`; serialised `agentStatus/agentStep/agentSince` (about 565) | an `agent` object on the tab; add `role` there (P3). |
| Single-agent stream | `agent_service.py:3404 /agent/run/stream` | the pattern to copy: auth (`_is_trusted_request`), target resolution, `TurnRecorder`, event queue, SSE, cancellation via `active_tasks`. |
| Approvals | `agent_service.py:4045 _pending_approvals`, `_await_user_approval`, `/agent/orchestrate/approve` | generalise in P5. |
| Helpers | `agent_service.py:3755 HelperAgentManager`, `3970 _build_delegation_tools`, `3999 DELEGATION_PROMPT` | moved to `services/conductor/lanes/helpers.py` in P5. |
| Worker task function | `agent_service.py:3675 make_worker_task_fn(brief, inbox)` | sources come from `tool_traces[*].args.url` (harness calls have none: fixed in P1). |
| Depth rule | `services/orchestrator.py:465 _DEPTH_RE` | |
| Chat store | `services/chat_store.py: ChatStore` (SQLite `~/.comex/chats.db`, or `COMEX_CHAT_DB_PATH`) | the workspace uses the same file through its own connection (WAL). |
| Turn recording | `services/conversation.py: TurnRecorder.open/observe/finish`, `pick_result_tab` | `finish(..., extra=...)` stores meta that the UI restores. |
| Entity keys | `graph/entity_resolution.py: extract_domain, normalize_name, canonical_key(domain, product_id=None, name=...)` | |
| Checks | `services/program_checks.py` | `run_check`, `compare_region`: reuse ideas for T1 validation. |
| UI chat | `src/components/Chat/ChatDrawer.jsx` | `handleSend` (1112), `runSingleAgent` (1014), `executeSingleAgentAction` (605; SSE parsing), `runMultiAgent` (895), `RunPanel` (106), `respondToApproval` (864), `tidyAgentTabs` (890), `renderMessage` (1285). |
| UI animation | `src/components/Chat/LiveStage.jsx: OrbitMark, SwarmOrbit({agents, phase}), ShimmerLabel({text}), SwarmStage` | reuse; do not modify `SwarmStage`. |
| UI preview | `scripts/ui_preview.py` | mock backend on 8791; scenes; refuses to submit unless the mock is proven. Extend it with protocol-2 scenes. |
| Tests | `tests/` (pytest), `tests/browser_lab.py`, `tests/fixtures/browser/*.html`, `electron/*.test.mjs` | name clash: `tests/test_dispatch_validation.py` already exists (old tool-argument validation). Name the new tests `test_conductor_*.py`. |
| Benchmarks | `benchmarks/isolated_stack.py: start(backend_dir, log_dir, trace, extra_env)`, `hybrid_scenarios.py`, `benchmark_research_paths.py`, `programs_report.py` | the new harness goes in `benchmarks/conductor/`. |

## 6. Gotchas learned the hard way

- **The router** (9Router, `OPENAI_BASE_URL=http://localhost:20128/v1`) answers with an SSE stream even when `stream`
  is not requested. Use the OpenAI or LangChain clients, never raw `r.json()`.
- **The router's per-call floor** is about 3 s; other providers on it fail often (401, 503, 404). Do not assume a
  model swap helps without measuring.
- **Kùzu:**
  - after an unclean exit, the replay breaks FTS-indexed rows and the next update SIGBUSes;
  - `checkpoint_threshold=0` causes segfaults; do not use it;
  - new hot-path data goes to SQLite, not Kùzu.
- **Amazon hides accessibility labels at `left:-10000px`.** Visible-text checks must use real visibility. `extract`
  already handles this.
- **`target=_blank` links:** agent tabs open them in place (`electron/main.js` window-open handler). Do not break this.
- **Electron views that are not shown** are detached in `syncActiveView`; Chromium may throttle their timers (P0 measures this).
- **An agent tab id must match** `^[a-zA-Z0-9_\-:]{1,100}$` (`AGENT_TAB_ID_PATTERN`).
- **The Single/Multi switch** lives in ChatDrawer state `isMultiAgentMode`. The new `ModeControl` only appears when
  the orchestration setting is "Conductor".
- **The harness pool:** each call re-selects its tab with `set_session`, and the tab title gets a 🐴 prefix (a
  browser-harness marker). Readers do not use the harness at all.
- **`evaluate` is V8 side-effect-free:** some APIs throw under it, for example anything that writes or `fetch`. T0 and T1
  extractor JS must use only reads (`querySelectorAll`, `textContent`, `JSON.parse`, `getAttribute`). If an extractor
  needs `fetch` (the Sheets CSV), use `page_script` on a context that permits it, as `program_checks.SHEETS_CSV_JS` does.
- **Background `asyncio.create_task`** must keep a reference, or it can be garbage-collected. Keep tasks in a set on
  the run object, and discard them in the done callback.

## 7. Glossary

| Term | Meaning |
|---|---|
| **Conductor / lead** | the one agent per conversation that plans, decides and writes the verdict |
| **Branch** | one unit of planned work: `self`, `direct`, `scan` or `helper` |
| **Reader** | an agent tab used by a scan branch; read-only permissions; never activated |
| **Helper** | a short agent loop in its own tab, for interactive work |
| **Workspace** | the per-run (and per-conversation) table of items, values and evidence |
| **Verified** | a value whose quote was found in the page text by code, and whose value parses from the quote |
| **Milestone** | a moment when the conductor is woken: `sufficient`, `branch_blocked`, `all_done`, `user`, `deadline`, `stall` |
| **Digest** | the compact text summary of the workspace given to the conductor at a milestone |
| **Critical steps** | conductor model calls in sequence, plus the model calls of the longest branch chain, at each stage |
| **Arm A / B / C / D** | today's single agent / today's Multi pipeline / single agent + `scan` / full conductor |
