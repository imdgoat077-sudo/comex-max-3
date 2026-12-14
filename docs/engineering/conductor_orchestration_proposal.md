# Conductor: a fast multi-agent orchestration for Comex

Status: proposal, nothing implemented. Written 2026-10-13 for the active project (`Comex copy 19 - Cursor Multi - 2 copy 2`).

Builds on:
- `../../Comex copy 19 - Cursor Multi - 2/docs/engineering/orchestration_research.md` (where the time goes, earlier literature);
- `orchestration_proposal.md` (lead agent plus helpers), with the user's four safeguards.

All speed figures below are **estimates** from measured per-call costs, unless marked measured.

---

## 1. The problem in one paragraph

Almost all of a Comex run is waiting for the model.
- Measured: chess took 33.1 s, of which 0.25 s was browser work.
- One model call is 4–6 s, about 3 s of which is a fixed floor.

The current Multi pipeline puts as many calls as possible in a row:
- **plan** (10–17 s);
- **workers**, which start cold in new tabs with a 1,500-character summary;
- **wait for the slowest** (the minimum grace is now 120 s);
- **merge** (13–75 s).

Today's runs took 184–248 s for comparisons a single agent finishes in under a minute. Two follow-ups failed because the agent was not where the user was ("put it here"), and did not have the data it was meant to enter.

**The fix is not more agents. It is fewer model calls in a row, with parallel work hung off a short chain.**

## 2. What the newest research adds

| Source | Lesson | Use in Comex |
|---|---|---|
| Kimi K2.5 Agent Swarm ([blog](https://www.kimi.ai/blog/kimi-k2-5)) | Measure **critical steps**: per stage, orchestration overhead plus the slowest sub-agent. More agents only help if they shorten that path. Two failure modes: **serial collapse** (the orchestrator does everything alone when it could parallelise) and **spurious parallelism** (spawning without real decomposition). Up to 4.5× less wall-clock time on wide search, 80 % less in their internal evaluations. | Critical steps become the main benchmark metric. Detectors for both failure modes run in code. |
| A-MapReduce ([arXiv 2602.01331](https://arxiv.org/abs/2602.01331)) | Wide search as map (parallel retrieval per target) then reduce (one schema-consistent table): 45.8 % less running time than multi-agent baselines, with better item F1. | The fan-out lane is map/reduce, not a team of chatty agents. |
| InfoSeeker ([arXiv 2604.02971](https://arxiv.org/abs/2604.02971)) | Host, managers and parallel workers with strict context isolation: 3–5× faster. | Workers return compact rows. Raw pages never reach the conductor's context. |
| Web2BigTable ([arXiv 2604.27221](https://arxiv.org/abs/2604.27221)) | Deep tasks benefit more from depth in sequence than from breadth; they used 5 workers. | Breadth goes to parallel reads; depth stays on a short chain with the conductor. |
| Parallel WebBench ([arXiv 2606.20724](https://arxiv.org/abs/2606.20724)) | Agents that finish but fail: search loops, stopping on partial answers, and **synthesis collapse** (evidence was retrieved but the answer is wrong). | A coverage check in code before the final answer, and a final answer written from a table. |
| WideSearch ([arXiv 2508.07999](https://arxiv.org/abs/2508.07999)) | On wide fact gathering, most systems are near 0 % full success, while humans cross-checking reach almost 100 %. | Completeness has to be checked in code, not trusted to the model. |
| Anthropic multi-agent research ([post](https://www.anthropic.com/engineering/multi-agent-research-system)) | Effort scaling rules; precise briefs; subagents as filters that return condensed findings or references. Their synchronous wait is the bottleneck they name. | Effort rules in the conductor's prompt; asynchronous joins. |
| Browser Use benchmark ([post](https://browser-use.com/posts/online-mind2web-benchmark)) | The fastest agent won by taking fewer steps, not by taking faster steps. | Every design choice is judged by steps removed from the chain. |
| Speculative Actions ([arXiv 2510.04371](https://arxiv.org/abs/2510.04371)), AsyncFC ([arXiv 2605.15077](https://arxiv.org/abs/2605.15077)), early tool execution ([write-up](https://www.generalcompute.com/blog/streaming-for-agents-why-partial-results-change-the-ux)) | Overlap waiting with work; start read-only work early; never speculate side effects. | Read-only prefetch during the first model call; a navigation starts as soon as its URL has streamed. |
| Chrome prerendering ([docs](https://developer.chrome.com/docs/web-platform/prerender-pages)) | A page can load in an invisible background context before it is needed. | Background loading of the next likely page (a later option). |

## 3. Design principles

1. **Optimise the critical path, measured in model calls.** Every feature must remove a call from the chain or overlap one.
2. **Agents only where judgement happens during interaction.** Reading pages in parallel is a function, not an agent.
3. **One owner per conversation.** The conductor owns the user's tab, the conversation's data and the final answer. "Here", "this" and "that sheet" always resolve, because the conductor is there.
4. **Results flow as data, not essays.** Rows with evidence go into a shared table; code dedupes, counts and checks coverage.
5. **Nobody waits idle.** Joins are events. Waiting costs no model calls. Partial results stream to the screen.
6. **No extra planning or routing call.** The conductor decides in its own turn.
7. **Read-only work may be speculative; side effects never are.** Approval and stop points stay where they are.

## 4. Architecture

```
user message
   │
   ▼
┌──────────────────────── CONDUCTOR (one agent loop per conversation, in the user's tab) ────────────────────────┐
│ owns: the conversation WORKSPACE (rows table, evidence, tabs, earlier results) and the final answer             │
│                                                                                                                 │
│ turn 0, before and during the first model call (no model, read-only):                                          │
│   recall + workspace digest + site recipes, plus a speculative first read (the obvious search page) in a       │
│   background tab                                                                                                │
│                                                                                                                 │
│ each turn it can:                                                                                               │
│   • act itself (typed tools, harness inside the boundary)                       ← lane C: judgement and actions │
│   • scan(targets, schema)  → returns at once; rows stream into the workspace    ← lane B: parallel read (map)   │
│   • start_helper(task, start_url, schema, kind)  → returns at once              ← lane H: interactive branches  │
│   • await_events(any | all | timeout)  → no model calls while waiting                                           │
│   • ask_user (approval), continue_helper (explicit handoff)                                                     │
│ final answer: written from the workspace table, streamed token by token                                         │
└──────────┬───────────────────────────────────────────┬──────────────────────────────────────────────────────────┘
           │                                           │
   lane B: SCAN (no agent loop)                lane H: HELPERS (short agent loops, max 4, depth 1)
   ┌──────────────────────────────┐            ┌─────────────────────────────────────────────┐
   │ N read-only tabs (cap 6–8),  │            │ own tab plus lease; starts on a pre-read    │
   │ goto_fast, text and links    │            │ page; brief = objective, schema, siblings,  │
   │ extracted deterministically  │            │ boundaries; budget of steps and time;       │
   │ per page: ONE parallel model │            │ returns rows plus status plus where it      │
   │ call → rows (or none if the  │            │ stopped (never an empty answer)             │
   │ text is small: see 4.2)      │            └──────────────────────┬──────────────────────┘
   └──────────────┬───────────────┘                                   │
                  └───────────────────────┬───────────────────────────┘
                                          ▼
                 WORKSPACE (per conversation, persisted in the chat store)
                 rows keyed by entity (graph/entity_resolution.py) · evidence url plus quote per field ·
                 coverage per requested field · events → conductor inbox and live UI table
```

Kept from today, unchanged: leases, visible agent tabs in the chat's tab group, stopping on tab close or group close, the
conversation store, stop points at sign-in and payment, untrusted-data delimiters.

### 4.1 Lane C: the conductor works itself

- It is the existing single-agent loop, pinned to the user's tab, with the workspace digest in its context.
- **It replaces the Single/Multi switch.** There is one mode. The old switch becomes a breadth hint ("prefer scanning
  and helpers").
- A follow-up ("put it here", "add the marks too") runs in place, with the earlier rows available as data, not as a
  1,500-character summary. Both of today's failures disappear by construction.

### 4.2 Lane B: `scan`, parallel reading without agents

`scan(targets: [url | {query, site}], schema: {fields}, depth: "list" | "item")`
- Opens up to 6–8 read-only tabs at once, in a collapsed "Reading N pages" group, visible but never taking focus.
- Each page uses `goto_fast` (returns when the text is readable), with a hard 8 s cap per page.
- CAPTCHA or a 403/429 triggers a switch to another search route (as today).
- Extraction is deterministic: main text, links, tables (`browser_read_table` logic).
- The model is called per page only when it pays:
  - if all pages together fit in a small budget (about 12k characters), the conductor reads the compact text directly:
    no extra call;
  - otherwise each page gets **one model call in parallel** that returns rows for `schema`, with an evidence quote per
    field. These calls share an identical prompt prefix, so provider prefix caching can hit. They can run on the
    fastest model variant if measurement shows that helps.
- Rows go into the workspace as each page finishes. The UI table fills in live.
- **Critical path: page load (about 2–3 s) plus at most one parallel call (about 4 s).** Today a worker spends 3–6
  calls in a row reaching and reading pages.
- `depth: "item"` scans the item pages found by a list scan (papers, products) in parallel. That is "deep research"
  without a deep chain.
- Tabs are read-only by permission: the tool service gives them a read profile, so no click, type or submit is
  possible. Tabs cited in the answer stay open; the rest close when the answer is given (the existing result-tab logic).

### 4.3 Lane H: helpers, for branches that need interaction

`start_helper(task, start_url, schema, kind: research | action, budget)`
- For filters, pagination with decisions, sign-in state, multi-step flows on one site. Not for reading.
- The helper starts on a page that is already loading or read (prefetch), with a precise brief:
  - the objective;
  - the schema to fill;
  - what its siblings own;
  - where to stop;
  - the grounding rule.
- It returns rows plus a status (`complete | partial | blocked | failed`) plus where it stopped. **An empty reply is
  replaced in code by a report built from its steps.**
- `continue_helper(id, instruction)` resumes a finished helper in its own tab, with its own history. That is the
  explicit, authorised handoff: a tab switch alone never grants control.
- Late results carry run and conversation ids, and are dropped if their run is over.

### 4.4 Joins, sufficiency and the final answer

- `await_events(mode)` returns on the next row batch or helper status (`any`), on everything (`all`), or at a timeout.
  It costs no model call while waiting.
- **Sufficiency in code:** the workspace tracks which requested fields each item has, with evidence. When N items are
  complete, where N is the user's count or a default, the conductor is told and can stop the remaining branches. This
  replaces the straggler timer.
- **Coverage check before answering (against synthesis collapse):**
  - fields with no evidence are marked "not shown";
  - items reported by only one source are flagged;
  - conflicts between sources are listed.
- **The final answer is written from the table** (a short prompt) and streamed. The first words appear within about
  1–2 s of the final call starting.

### 4.5 Speed layer (applies to every lane)

| Technique | What it removes | Notes |
|---|---|---|
| Stream the final answer | 4–8 s of blank screen on every run | the answer is sent only when complete today |
| Speculative first read during call 1 | one call or one page load on information requests | read-only, discarded if not used |
| Early dispatch of a navigation once its URL has streamed | about 1–2 s per navigating step | read-only steps only |
| Run one turn's independent tool calls concurrently | page loads in sequence | today they run in sequence |
| Shared stable prompt prefix (system plus tools first, volatile parts last) | prompt cost on parallel calls | Gemini implicit caching works on shared prefixes |
| Fold old tool results into notes | slower calls late in long runs | keep every number and link the answer could cite |
| Site recipes (search URL templates learned from use) | 2–3 calls per known site | memory already stores site lessons |
| Warm pools: harness connections (exists), one spare tab | start-up time | small |
| Model tiering (fast variant for scan extraction) | maybe 0.5–2 s per scan call | measure first |

### 4.6 Spawn policy without a planner call

- **Effort rules in the conductor's prompt** (adapted from Anthropic):
  - a fact or a single site → act alone;
  - 2–8 sources to read → `scan`;
  - 10–100 items → `scan` in batches;
  - interactive work on 2 or more sites → one helper per site;
  - deep reading → list `scan`, then item `scan`.
- **Detectors in code**, from Kimi's failure modes:
  - *serial collapse*: the conductor navigates and reads 3 or more pages in a row → hint "batch these with scan";
  - *spurious parallelism*: a helper for a single read, or two branches on the same page → refused with the reason.
- Both are logged, so the benchmark measures missed and unneeded parallelism, as the user asked.

### 4.7 Safety

- **Decision (user, 2026-10-13): the harness stays unsandboxed, with full CDP access, as it is now.** It is not put
  behind a sandbox or a tab-scoped proxy.
  - The accepted trade-off: harness code can reach other tabs, files and the network, so a malicious page that steers
    the model could misuse that.
- Harness steps are still **recorded**, not restricted: navigations it makes are logged from CDP events, so citations
  and step labels work again.
- Scan tabs are read-only by permission. Speculation is read-only.
- Actions (cart, booking, form, posting) only by the conductor in place or an action helper, with `ask_user` for
  anything the user did not spell out, and the existing stop points.
- Uploading user data to a third-party site (today's EtherCalc POST) counts as a consequential action and needs approval.

### 4.8 What the user sees

- The chat shows a live **results table** filling in, and a compact lane strip: "Reading 5 pages · 2 helpers working".
- Each agent tab shows its status (exists). Failures say how far each branch got.
- One mode; no switch to get wrong.

## 5. Expected critical path by task (estimates; per-call cost about 4.5 s, page load 2–3 s)

| Task | Today | Conductor | Chain |
|---|---|---|---|
| Quick lookup ("latest NVIDIA GPU price") | single: 20–30 s | **8–10 s**, first words at about 6 s | call 1 (speculative search page already read) → streamed answer |
| Compare 3 shops (list level) | multi: 184–248 s measured | **14–18 s**, table visible at about 10 s | call 1 `scan` → load plus one parallel extraction → streamed answer |
| Best papers, deep (8 items read in full) | multi deep mode: minutes | **25–30 s** | call 1 list `scan` → call 2 item `scan` of 8 → answer |
| Wide (50 products × 4 fields) | not feasible today | **40–60 s** | list scans in batches of 8, parallel extraction, table answer |
| Interactive on 3 sites (filters, variants) | multi: 3–4 min | **35–45 s** | 3 helpers in parallel (slowest about 5 calls) plus conductor 2 calls |
| "Put it here" / "add marks to the sheet" | failed today | **10–20 s** | conductor in place, data from the workspace, 2–4 calls |

Even if every per-call figure is 50 % worse, the chains are 3–6× shorter than today's.

## 6. What is reused, added and retired

- **Reused:**
  - `MultiAgentOrchestrator` runs and leases (for helpers and scan tabs);
  - `_prefetch_pages` (scan's loader);
  - `goto_fast`;
  - `browser_read_table`;
  - `graph/entity_resolution.py` (row keys);
  - the chat store (workspace persistence);
  - helper events (UI);
  - the result-tab logic;
  - program checks (coverage and verification ideas).
- **Added:**
  - the workspace table;
  - `scan`;
  - `await_events`;
  - `ask_user`;
  - `continue_helper`;
  - harness step recording;
  - final-answer streaming;
  - the detectors;
  - the critical-path timeline.
- **Retired after the gate:** the planner, synthesis and straggler pipeline (`decompose_request_via_llm`,
  `synthesize_final_answer`, `_run_follow_up`), and the meaning of the Single/Multi switch.
- **Retired at once:** the raised budgets as defaults (600–1200 s deadlines, 120 s straggler minimum). Deep work becomes
  item scans, not long agents.

## 7. Plan, with a gate at each step

0. **Measure** (needs the user's go-ahead; live model calls through the router):
   - the per-call floor and concurrency of the proxy at 1, 4 and 8 calls at once;
   - prompt-size cost;
   - prefix-cache hits;
   - streaming time to first token.

   These set the scan concurrency and whether tiering pays.
1. **Stop the bleeding** (small, today's failures):
   - follow-ups and actions run in the user's tab, even in Multi mode;
   - an empty reply becomes "how far I got";
   - the default budgets are restored;
   - harness steps are recorded.
2. Workspace table, plus streaming the final answer.
3. `scan` (lane B), with read-only tab permission and the live table.
4. Event joins, sufficiency and the coverage check.
5. Helpers v2 (lane H): pre-read start, schema briefs, status reports, `continue_helper`.
6. Harness step recording: navigations and step labels from CDP events. There is no sandbox, by the user's decision.
7. Speed layer: speculative first read, early dispatch, concurrent tool calls, folding, recipes, tiering. Each one is
   kept only if it measurably shortens the chain.
8. Retire the old pipeline once the gate passes.

**Benchmark gate for every step:**
- arms: single (today), Multi pipeline (today) and conductor;
- 6 scenario types (section 5) plus the hybrid scenarios;
- 5 trials each, medians and ranges.

**Metrics:**
- critical steps;
- wall time;
- time to first words and to first row;
- model calls;
- quality: items with evidence and working links, fields marked "not shown", checks on the page;
- missed and unneeded parallelism;
- failures and recoveries.

A speedup that loses quality is reported as a trade-off.

## 8. Risks and open questions

- **Router concurrency.** 3 parallel calls stayed about 4.3 s (measured). 8 parallel scan calls plus helpers are
  untested. If the proxy throttles, scan falls back to the conductor reading text (zero extra calls) and lower
  concurrency.
- **Laptop memory.** 6–8 extra tabs are fine for a short scan; the cap is a setting.
- **The model must use `scan` and not serial browsing.** The tool design (a list argument), effort rules and the
  serial-collapse detector address this. Measured by the gate.
- **Sites that block parallel reads** (rate limits): per-site concurrency limit of 2, and search-engine fallback.
- **Extraction quality from a single call per page.** Every field carries an evidence quote; anything without one
  is "not shown".
