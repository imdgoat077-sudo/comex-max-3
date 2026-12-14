# Conductor v2: dispatch-first orchestration with a separate data plane

Status: proposal, nothing implemented. Written 2026-10-13.

This is the modified copy. The previous version is unchanged in `conductor_orchestration_proposal.md` (v1); if v2 is
not wanted, v1 stays the plan.

Builds on v1, `orchestration_proposal.md`, and `../../Comex copy 19 - Cursor Multi - 2/docs/engineering/orchestration_research.md`.

Standing decisions kept:
- the harness stays unsandboxed with full CDP access (user decision);
- visible agent tabs;
- approval before consequential actions;
- the Multi pipeline stays until the benchmark gate passes.

Speed figures are **estimates** unless marked measured.

---

## 0. What changed from v1, in one screen

v1 had the right core: one conductor per conversation, parallel reading without agents, short helpers, and joins
driven by events. Reading about 30 more papers turned up **14 weaknesses** (section 2). The biggest four:

1. **The conductor would still be the bottleneck.** In v1 it decides what to parallelise, and wakes up on events. An
   untrained model tends to do everything alone (Kimi calls this serial collapse; our model started 0 helpers in 10 runs).
   Waking on every event would chain model calls again.
2. **The parallel reading lane still called the model once per page.** That adds a stage, multiplies calls at once
   (router concurrency is unknown), and lets the extraction model invent evidence.
3. **Context design worked against the provider's cache.** v1 proposed changing tool lists and rewriting old results;
   both break the shared prompt prefix that makes calls cheaper and faster.
4. **There was no learning loop for orchestration itself.** Every request was planned from scratch, even repeated
   shapes like "compare X on Amazon and Flipkart".

**The v2 idea: split a control plane from a data plane.**
- **Control plane:** the few model calls that make decisions. They are kept off the critical path where possible, and
  happen at milestones, not per event.
- **Data plane:** all browser work and extraction. Deterministic first, massively parallel, streaming. It never needs a
  model to move data.
- A typical multi-source request costs **2 decision calls in sequence** (dispatch, verdict). Repeated request shapes
  can start before the first call.

## 1. Evidence base (new in this round, about 30 papers)

Earlier rounds covered LLMCompiler, Flash-Searcher, AsyncLM/AsyncFC, Speculative Actions, plan caching, AWM, AgentOccam,
AgentFold, Magentic-One, Plan-and-Act, MAST, Kimi K2.5, A-MapReduce, InfoSeeker, Web2BigTable, Parallel WebBench,
WideSearch and Anthropic's research system.

**When multi-agent helps, and when it hurts**
- *Towards a Science of Scaling Agent Systems* ([Google/MIT, arXiv 2512.08296](https://arxiv.org/abs/2512.08296),
  [blog](https://research.google/blog/towards-a-science-of-scaling-agent-systems-when-and-why-agent-systems-work/)), 180
  configurations:
  - centralized coordination: **+80.9 % on parallelisable tasks**;
  - every multi-agent variant: **−39 to −70 % on sequential tasks**;
  - error amplification: independent agents 17.2×, centralized 4.4× (the orchestrator acts as a validation bottleneck);
  - coordination cost grows with tool count.
- *Multi-Agent Collaboration via Evolving Orchestration* ([Puppeteer, NeurIPS 2025, arXiv 2505.19591](https://arxiv.org/abs/2505.19591)):
  a central policy that picks the next agent each step, trained by RL. It ends up with compact, cyclic structures, and
  is better at lower cost.
- *MaAS* ([ICML 2025, arXiv 2502.04180](https://arxiv.org/abs/2502.04180)): the architecture is chosen per query, from
  simple to elaborate, at 6–45 % of the inference cost of fixed systems.
- *AgentDropout* ([ACL 2025, arXiv 2503.18891](https://arxiv.org/abs/2503.18891)): removing redundant agents and messages
  cut tokens by about 20 % and raised scores.
- *ParallelSearch* ([arXiv 2508.09303](https://arxiv.org/abs/2508.09303)): a model trained to split independent
  sub-queries needed 2.34 model turns instead of 3.36. Untrained agents search in sequence by default.
- *Chain-of-Agents* ([arXiv 2508.13167](https://arxiv.org/abs/2508.13167)): multi-agent behaviour folded into one model,
  with much lower inference cost than prompted multi-agent frameworks.

**Hierarchies for web work**
- *Agent-E* ([arXiv 2407.13032](https://arxiv.org/abs/2407.13032)):
  - a planner and a browser navigator;
  - the page representation chosen per sub-task (text, input fields, all fields);
  - change observation: telling the agent what changed after each action;
  - 73.2 % on WebVoyager.
- *WebPilot* ([arXiv 2408.15978](https://arxiv.org/abs/2408.15978)): global re-planning after each sub-task result, plus a
  local search per sub-task.
- *WebWalker* ([ACL 2025, arXiv 2501.07572](https://arxiv.org/abs/2501.07572)): an explorer agent, and a critic that keeps
  memory and decides when there is enough to answer.
- *BrowseMaster* ([arXiv 2508.09129](https://arxiv.org/abs/2508.09129)):
  - a planner and a programmatic executor;
  - the planner re-plans when its confidence is low;
  - it names serial querying and noisy raw input as the main limits.
- *HiRA* ([arXiv 2507.02652](https://arxiv.org/abs/2507.02652)): planning decoupled from execution by expert agents.
- *OWL / Workforce* ([NeurIPS 2025, arXiv 2505.23885](https://arxiv.org/abs/2505.23885)): planner, coordinator and
  workers, 69.7 % on GAIA.
- *Blackboard multi-agent systems* ([arXiv 2510.01285](https://arxiv.org/abs/2510.01285), [arXiv 2507.01701](https://arxiv.org/abs/2507.01701)):
  a shared board that agents answer from by capability; better success with fewer tokens.

**Speed through execution, not through the model**
- *Sherlock* ([Microsoft, arXiv 2511.00330](https://arxiv.org/abs/2511.00330)): later steps run speculatively while
  verification proceeds, with rollback on failure; up to 48.7 % less execution time. Verifiers only where errors are likely.
- *Dynamic Speculative Agent Planning* ([ICLR 2026, arXiv 2509.01920](https://arxiv.org/abs/2509.01920)): lossless
  speculation tuned online, 30 % lower cost at the same speed.
- *Conveyor* ([arXiv 2406.00059](https://arxiv.org/abs/2406.00059)): tools start while the model is still decoding; up to
  38.8 % lower latency, less for quick tools.
- *ALTO* ([arXiv 2403.04311](https://arxiv.org/abs/2403.04311)): stream partial outputs between pipeline stages; up to 3×
  throughput and 1.8× lower tail latency.
- *Context rot* ([Chroma 2025](https://trychroma.com/research/context-rot)): reliability falls as input grows, even on
  simple tasks.
- *Context engineering for agents* ([Manus](https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus)):
  - the KV-cache hit rate is the most important production metric, with about 100:1 input to output;
  - stable prefix, append-only context;
  - mask tools instead of removing them;
  - compression that can be undone (keep the URL, drop the page);
  - restate the plan at the end of the context;
  - keep errors in the context.

**Skills and site tools**
- *WALT* ([ICLR 2026, arXiv 2510.01524](https://arxiv.org/abs/2510.01524)): a site's own search, filter and sort turned
  into callable tools; higher success with fewer steps.
- *SkillWeaver* ([arXiv 2504.07079](https://arxiv.org/abs/2504.07079)): agents discover and harden skills as functions;
  +31.8 % on WebArena; skills transfer to weaker agents.
- *WebMCP* ([W3C community draft](https://webmachinelearning.github.io/webmcp/)): sites register tools for agents in the
  browser; an early Chrome preview exists.

**Evaluation lessons**
- *An Illusion of Progress?* ([Online-Mind2Web, arXiv 2504.01382](https://arxiv.org/abs/2504.01382)): agents do much
  worse on live sites than earlier benchmarks suggested.
- *AI Agents That Matter* ([arXiv 2407.01502](https://arxiv.org/abs/2407.01502)): simple baselines match complex agents
  at up to 50× lower cost; judge on a cost-and-accuracy frontier.
- *Efficient Agents* ([OPPO, arXiv 2508.02694](https://arxiv.org/abs/2508.02694)): 96.7 % of the performance at 28 %
  better cost per success; many components were not worth their cost.
- *Mind2Web 2* ([NeurIPS 2025, arXiv 2506.21506](https://arxiv.org/abs/2506.21506)): an agent judge checks both
  correctness and source attribution on long, changing tasks.
- *Who&When* ([ICML 2025, arXiv 2505.00212](https://arxiv.org/abs/2505.00212)): after the fact, the failing agent was
  identified only 53.5 % of the time and the failing step 14.2 %. Attribution has to be built in, not inferred later.
- *Agent S3, behaviour best-of-N* ([arXiv 2510.02250](https://arxiv.org/abs/2510.02250)): parallel rollouts plus a judge
  raise reliability, at a multiple of the cost.

**Security of multi-agent web systems**
- *Multi-Agent Systems Execute Arbitrary Malicious Code* ([COLM 2025, arXiv 2503.12188](https://arxiv.org/abs/2503.12188)):
  web content hijacked orchestrators into running attacker code in 58–90 % of trials.
- *Prompt Infection* ([arXiv 2410.07283](https://arxiv.org/abs/2410.07283)): injections copy themselves from agent to
  agent. Tagging each message with its source reduces the spread.
- *Design Patterns for Securing LLM Agents* ([arXiv 2506.08837](https://arxiv.org/abs/2506.08837)): map-reduce with
  constrained sub-agent outputs, dual LLM, plan-then-execute, context minimisation.
- *WASP* ([NeurIPS 2025, arXiv 2504.18575](https://arxiv.org/abs/2504.18575)): web agents start following injected
  instructions 16–86 % of the time.

## 2. Weaknesses of v1, and the v2 fix for each

| # | Weakness in v1 | Evidence | v2 fix |
|---|---|---|---|
| W1 | The conductor must decide to parallelise, and untrained models tend to do everything alone | Kimi; ParallelSearch; our 0 of 10 helper spawns | **Dispatch-first**: the first tool call is a structured `dispatch` plan (3.3); **instant dispatch** from cached plans at turn 0 (3.2); a serial-collapse detector |
| W2 | The conductor wakes on every event, which chains model calls again and causes "distracting updates" | Anthropic; AgentDropout | **Milestone wake-ups** only (3.7); the data plane accumulates rows without a model |
| W3 | Scan made one model call per page: an extra stage, many calls at once, evidence it could invent | A-MapReduce; WideSearch; Parallel WebBench | **Tiered extraction**: APIs, embedded structured data and learned site extractors first; batched model extraction last; **evidence checked against the page in code** (3.4, 3.6) |
| W4 | List reading, then item reading, then the answer, each waiting for the whole previous stage | ALTO; Sherlock | **Pipelining**: an item read starts as soon as its list row arrives (3.5) |
| W5 | Changing tool lists and rewriting old results break the provider's prefix cache | Manus | **One stable shared prefix**; tool subsets enforced at run time; append-only context; compression that can be undone (3.9) |
| W6 | A long merged table written by the model takes a long time to stream | Manus's 100:1 ratio; output cost | **The UI renders the table from the workspace**; the model writes only a short verdict (3.8) |
| W7 | No browser-level scheduling: tabs compete for CPU, background tabs are throttled, same-site bursts trigger blocks | Electron: no `backgroundThrottling` setting (Chromium throttles hidden views) | **A browser scheduler** with per-site limits, priority for the critical path, reused tabs, throttling off for agent tabs (3.5) |
| W8 | No model-call scheduling: parallel lanes multiply 429/503 errors, and nothing gives priority to the critical path | memory notes on router outages | **A model-call scheduler** with priorities, a measured concurrency cap, retry with jitter, a fallback model id (3.13) |
| W9 | The effort rules did not say plainly that dependent chains must never be split | Google: −39 to −70 % on sequential tasks | **A rule in code**: `dispatch` refuses to split a dependent chain (checkout, form, game) across agents (3.3) |
| W10 | Sufficiency could stop too early or be satisfied by weak evidence | Parallel WebBench; WideSearch | **Sufficiency needs verified fields and enough source diversity**; anytime answers that keep refining briefly (3.6) |
| W11 | Every request planned from scratch | APC; WALT; SkillWeaver; MaAS | **A learning loop**: a plan cache, verified site tools, statistics on which plan shapes won (3.12) |
| W12 | Failures hard to explain afterwards | Who&When: 53.5 % / 14.2 % | **Attribution built in**: every value carries its lane, branch and step; per-branch timelines (3.13) |
| W13 | Speculation could leak private data or touch logged-in pages | privacy | **Speculation only for public-information requests**, never with conversation data in the URL, and only to recipe or search URLs (3.2) |
| W14 | The evaluation could not tell whether the extra machinery is worth it | AI Agents That Matter; Efficient Agents | **A simple baseline arm and ablations**; every component has a kill criterion (5, 6) |

## 3. Architecture

```
 user message ─┬────────────────────────────────────────────────────────────────────────────────────────────────┐
               │ TURN 0 (no model, under 100 ms to decide)                                                     │
               │  plan cache match? ──yes──► INSTANT DISPATCH (read-only branches start now)                   │
               │  recipes for named sites; public-info request? ──► speculative first read                     │
               ▼                                                                                                │
 ┌──────────────────────────── CONTROL PLANE: the CONDUCTOR (one per conversation) ─────────────────────────────┐ │
 │ call 1: dispatch(plan)  ← required first tool call; confirms or replaces an instant dispatch                 │ │
 │ … sleeps (no model) …                                                                                        │ │
 │ wake on MILESTONE: sufficiency | branch blocked or failed | all done | user message or approval | deadline    │ │
 │ call k: decide → more dispatch | act itself in its home tab | verdict (short, streamed)                       │ │
 └──────────────┬───────────────────────────────────────────────────────────────────────────────────────────────┘ │
                │ branches                                                                                          │
 ┌──────────────▼──────────────────────── DATA PLANE (no model needed to move data) ───────────────────────────────▼┐
 │ L0 DIRECT   APIs (OpenAlex, arXiv, Crossref, Wikipedia, Sheets CSV), WebMCP tools, site JSON  → rows               │
 │ L1 SCAN     read-only tabs (scheduler), goto_fast → extract tiers:                                                │
 │             T0 embedded structured data (JSON-LD, microdata, tables)  T1 learned site extractor (verified JS)      │
 │             T2 batched quarantined model extraction (no tools, schema JSON, quote per field)                      │
 │ L2 HELPERS  short agent loops for interactive branches (max 4, depth 1), pre-opened pages, rows plus status       │
 │ pipelining: list rows stream into item scans; extraction streams into the workspace                              │
 │ schedulers: browser (tab cap, per-site cap, priority, throttling off) · model calls (priority, cap, retry)        │
 └──────────────┬───────────────────────────────────────────────────────────────────────────────────────────────────┘
                ▼
 WORKSPACE (per conversation, in the chat store)
   items · fields(value, unit, source url, quote, VERIFIED, lane/branch/step, fetched_at) · branches(status, timings)
   coverage and sufficiency computed in code · live UI table · digest to the conductor at each wake-up
```

### 3.1 Control plane and data plane

- The conductor never reads raw scanned pages. It reads the **workspace digest**: items, coverage, conflicts, failures.
  It reads raw content only for pages it works on itself.
- That keeps its context small and its calls fast (context rot, Manus). It also follows the map-reduce security pattern:
  untrusted text reaches it only as typed, verified values with source tags.
- The data plane is code plus at most one batched extraction call per batch. It never waits for the conductor.

### 3.2 Turn 0: start before the first model call

- **Plan cache** (Agentic Plan Caching, MaAS):
  - every finished run stores its dispatch plan, its request shape (task type, sites, fields, counts) and its outcome;
  - a new request is matched by a cheap matcher (keywords and entities, no model);
  - on a confident match, read-only branches start immediately with the cached shape, filled with the new query;
  - the conductor's first call then confirms, edits or cancels them.
- **Speculative first read:** for a public-information request with no plan match, the obvious recipe or search page
  loads in the background.
- **Privacy rule (W13).** Speculation never:
  - runs for personal-portal tasks ("my marks", "my attendance");
  - puts conversation data in a URL;
  - opens anything but recipe or search URLs.
- **Lossless.** Speculated work is read-only. If the conductor does not use it, it is dropped. The cost is browser time,
  not model calls.

### 3.3 Dispatch-first conductor

- The conductor's first tool call is `dispatch`. It is required, set with `tool_choice` if the router supports it,
  otherwise by prompt plus a runtime check.

```
dispatch(
  goal, deliverable: {kind: table | answer | action | edit, fields: [...], count?},
  branches: [{id, kind: self | direct | scan | helper, targets | task, depends_on?, then?: item_scan(top_k), stop_when?}],
  done_when: {verified_items: N, fields: [...], min_sources: k}
)
```

- **A simple request is a dispatch with one `self` branch.** There is no extra call; it only names the deliverable.
- **Validation in code:**
  - two branches on the same target are merged (spurious parallelism);
  - a dependent chain (checkout, form, game, an edit in the user's tab) split across agents is refused (W9);
  - helpers for pure reading are turned into scans.
- **Effort rules in the prompt** (Anthropic and Google findings):

  | Request | Plan |
  |---|---|
  | facts, one site | `self` |
  | 2–8 sources | `scan` / `direct` |
  | 10–100 items | batched `scan` |
  | interactive on 2 or more sites | one helper per site |
  | deep reading | list `scan`, then item `scan` via `then` |
  | sequential flow | `self` only |

- **Serial-collapse detector:** if the conductor reads 3 or more pages one after another, the runtime replies "batch
  these with scan" and logs it.

### 3.4 Data plane lanes

**L0 direct** (*Beyond Browsing*, WALT)
- Structured sources first: scholarly APIs (OpenAlex, arXiv, Crossref), Wikipedia's API, a site's own JSON endpoints
  found by recipes, the Google Sheets CSV view (exists), and WebMCP tools when a site registers them.
- Rows arrive with no rendering and no model.

**L1 scan**
- Read-only tabs from the browser scheduler: `goto_fast`, 8 s per page, CAPTCHA fallback (exists).
- Extraction tiers, cheapest first:
  - **T0:** JSON-LD / schema.org (Product, Offer, AggregateRating, ScholarlyArticle, Event), microdata, OpenGraph, and
    HTML tables (`browser_read_table` logic). Deterministic, about 0 s.
  - **T1:** a learned site extractor: a read-only JS function per site and page type, learned from earlier runs and
    promoted only after independent checks pass (the program-check and skill-status machinery exists; SkillWeaver,
    WALT). Deterministic.
  - **T2:** quarantined model extraction.
    - Pages are batched up to about 12k characters per call.
    - There are no tools; output is schema-constrained JSON with a verbatim quote per field.
    - It may run on the fastest model variant if measurement shows that pays.
- **Evidence check in code (W3):** a field is VERIFIED only if its quote occurs in the page text, after whitespace
  normalisation, and its value parses from the quote (numbers, currency, dates). Otherwise it is stored as unverified
  and shown as "not shown".

**L2 helpers** (3.10). For interaction only.

### 3.5 Pipelining and schedulers

- **Streaming between stages (W4):**
  - a list branch with `then: item_scan(top_k)` enqueues each item read as soon as its row is verified;
  - extraction batches flush every 1–2 s or when full;
  - the deep-research chain becomes list → items → verdict, overlapped instead of in sequence.
- **Browser scheduler (W7):**
  - global tab cap adaptive to the machine (for example 6 on 8 GB, 10 on 16 GB or more);
  - per-site cap of 2 with a small delay between requests;
  - priority: branches the conductor is waiting on, then normal, then speculative;
  - warm tabs are reused (navigate instead of opening);
  - `backgroundThrottling: false` for agent views, so hidden tabs are not slowed (measure the effect first);
  - scan tabs stay in a collapsed "Readers" group.
- **Early dispatch (Conveyor):** when the router streams tool arguments, a read-only navigation starts once its URL is
  complete. Gemini may send the whole call at once; measure before relying on it.

### 3.6 Workspace, sufficiency and anytime answers

- **Rows:**
  - items are keyed conservatively (model number, ASIN, DOI, ISBN; otherwise domain plus normalised name);
  - likely duplicates are flagged, not merged;
  - each field keeps its value, unit, source URL, quote, verified flag, lane, branch, step and fetch time.
- **Earlier turns' tables stay available**, so "add it to the sheet" uses real data.
- **Volatile fields** (price, stock) are re-read before any action (freshness).
- **Sufficiency (W10)** means all of:
  - N items with every requested field VERIFIED;
  - at least `min_sources` distinct sites where the task is comparative;
  - no open conflicts on decisive fields.
- **Anytime answer:** the verdict is given at sufficiency, while the remaining branches continue for up to about 10 s and
  update the table live. A follow-up note is written only if a decisive value changes.

### 3.7 Milestone wake-ups (W2)

- The conductor sleeps after a dispatch. The runtime wakes it once for each of:
  - **sufficiency reached**;
  - **a branch blocked or failed** that the plan cannot route around by itself (retry and fallback routes are automatic);
  - **all branches done**;
  - **a user message or approval answer**;
  - **a deadline**.
- Events between wake-ups are coalesced into one digest.
- A typical comparison costs **2 conductor calls**: dispatch and verdict.

### 3.8 The answer (W6)

- The table in the chat is rendered from the workspace: sortable, each value linked to its source, unverified values
  marked "not shown".
- The conductor's verdict is short and streamed: recommendation, why, conflicts, what is missing. Fewer output tokens
  means a faster finish.
- For prose questions, the answer is written from the verified evidence digest, not from raw pages.

### 3.9 Context engineering for every agent (W5)

- **One shared stable prefix** for the conductor, helpers and extraction: the same core system text and **the same full
  tool list**, serialised deterministically.
  - The role, the time, the page summary and the workspace digest come after it.
  - Helpers running at the same time then share a cacheable prefix.
- **Tool subsets enforced at run time** ("not available in this role"), never by changing the list (Manus masking).
  Gemini's allowed-function-names setting can be used if the router passes it through.
- **Append-only within a run.** When a context passes a threshold, old observations become handles (URL plus row ids)
  that can be restored on demand.
- **Restate at the end** of every wake-up: goal, deliverable, coverage, open branches.
- **Keep errors in the context.**
- **Measure** cached-token counts if the router reports them.

### 3.10 Helpers v2

- **Brief contract:**
  - objective;
  - deliverable schema;
  - owned scope and what siblings own;
  - stop rule (including sign-in and payment);
  - step and time budget;
  - grounding rule.
- **Start:** on a page that is already loading or read, with the site's recipes and the relevant slice of the workspace.
- **Output:**
  - rows, through the same evidence check;
  - a status (`complete | partial | blocked | failed`);
  - where it stopped.
  - An empty reply is replaced in code by a report built from its steps.
- **`continue_helper(id, instruction)`** resumes a finished helper in its tab with its history. It is the only handoff;
  leases are unchanged.
- **Budgets follow the critical path.** If a helper is the last open branch, the conductor (at that milestone) extends
  it or stops it.

### 3.11 Security, consistent with the user's decision

- The harness is unchanged: unsandboxed, with full CDP.
- The data-plane design limits how untrusted text reaches the conductor:
  - extraction has no tools;
  - values are typed, length-capped, checked against the page and tagged with their source (the map-reduce pattern;
    Prompt Infection's source tagging).
- The research is clear that this is a mitigation, not a guarantee. The 58–90 % hijacking rates were measured on
  orchestrators that could run code.
- Consequential actions (cart, booking, submit, post, and uploading the user's data to a third-party site such as
  today's EtherCalc write) need `ask_user` unless the user spelled them out. The stop points at sign-in and payment stay.

### 3.12 Learning loop (W11)

- **Plan cache** (3.2), with hit rate and outcome tracked.
- **Site tools:**
  - search URL templates, list extractors, filters, sort;
  - learned from successful runs and promoted after independent checks (exists);
  - demoted after repeated failures (exists).
- **Orchestration statistics:** for each task type, the plan shape, critical steps, quality and failures. Effort rules
  and plan-cache entries are tuned from these. There is no model training; this is the lightweight version of MaAS and
  Puppeteer.

### 3.13 Reliability and attribution

- **Model-call scheduler (W8):**
  - priority: conductor, then helpers, then extraction, then speculation;
  - a concurrency cap from measurement;
  - retry with jitter on 429/503;
  - a fallback model id;
  - the circuit-breaker idea from the old router code.
- **Checkpoints:** the workspace and branch states are in SQLite. After a backend restart, scans re-run and the
  conductor rebuilds from the workspace.
- **Attribution (W12):** every value records which lane, branch and step produced it. Each run stores a critical-path
  timeline (stage, slowest branch, wait reasons). A failure says which branch failed, where and why.

### 3.14 What the user sees

- A **team panel**: Lead, Readers (N tabs), Helpers (named, each with its tab and status). Multi-agent stays visible.
- The **live table** fills as rows are verified. Time to first row is the headline speed number.
- A **Solo / Team / Auto** control. Auto is the default; Team forces parallel plans; Solo forbids them.
- Honest progress: "3 of 5 shops read · 1 blocked (CAPTCHA, trying another route)".

## 4. Critical-path estimates (assumption: about 4.5 s per decision call, 2–3 s per page)

| Task | Today | v1 | **v2** | v2 chain |
|---|---|---|---|---|
| Quick lookup | 20–30 s | 8–10 s | **6–9 s** | speculative read during call 1, short verdict |
| Compare 3 shops | 184–248 s (measured, Multi) | 14–18 s | **8–12 s** (plan-cache hit 6–8 s), first row at about 3–4 s | dispatch → scan (T0/T1, no model) → verdict |
| Best papers, 8 read in full | minutes | 25–30 s | **15–20 s** | dispatch → L0 API lists → pipelined item reads → verdict |
| Wide: 50 items × 4 fields | not feasible | 40–60 s | **25–40 s** | batched scans, per-site caps, T0/T1 first |
| Interactive on 3 sites | 3–4 min | 35–45 s | **25–35 s** | dispatch → 3 helpers on pre-opened pages → verdict |
| "Add it to the sheet" | failed today | 10–20 s | **8–15 s** | `self`: workspace rows → one block entry with a read-back check |

If decision calls are twice as slow, the v2 chains still stay under 25 s for the comparison tasks, because the data
plane needs no model calls when T0/T1 hit.

## 5. Evaluation and gate

- **Arms:**
  - A: single agent (today);
  - B: Multi pipeline (today);
  - **C: simple baseline**: single agent plus `scan` only, no dispatch, cache or pipelining;
  - D: v2 complete;
  - plus **ablations** of D: no plan cache, no T0/T1, no pipelining, no milestone coalescing, no streaming verdict.
- **Tasks:** the six types in section 4 on **live sites**, plus the hybrid scenarios, 5 trials each, with a fixed answer
  key per task written before running.
- **Judge:** a Mind2Web 2-style agent judge with a rubric for correctness and source attribution. Every claimed value
  must trace to a quote on its cited page. Spot-checked by hand.
- **Metrics:**
  - wall time, time to first row, time to verdict;
  - critical steps (decision calls on the longest chain), total model calls and tokens;
  - field-level F1 against the key;
  - attribution precision;
  - share of "not shown";
  - dispatch errors (missed and unneeded parallelism, split dependent chains);
  - failures and recoveries;
  - cached-token share.
- **Pass:**
  - D is faster than B on every multi-source task with at least the same quality;
  - D is no more than 10 % slower than A on solo tasks;
  - D beats C on at least two task types.
  - **If C matches D, ship C**: the simpler system wins (AI Agents That Matter).
- **Kill criteria** (each component is removed if, after the gate):

  | Component | Removed if |
  |---|---|
  | plan cache | hit rate under 20 % or wrong-plan rate over 10 % |
  | T2 extraction | F1 more than 5 points below the conductor reading the text directly |
  | pipelining | saves less than 15 % on deep tasks |
  | early dispatch | the router does not stream arguments |
  | tiering | saves less than 1 s per call |
  | scan concurrency above the measured router cap | always (capped) |

## 6. Plan (each step gated; nothing starts without the user's go-ahead)

0. **Measure** (live model calls through the router, isolated stack):
   - per-call floor;
   - concurrency at 1, 4 and 8 calls at once;
   - prompt-size cost;
   - cached-token reporting;
   - `tool_choice` and allowed-function support;
   - streamed tool arguments;
   - the effect of background throttling on agent-tab load times.
1. **Stop the bleeding:**
   - follow-ups and actions run in the user's tab;
   - "how far I got" instead of an empty reply;
   - default budgets restored;
   - harness navigations recorded.
2. **Workspace** (rows with evidence and provenance), the UI table, and the streamed short verdict.
3. **Data plane v1:** L1 scan with T0 and the T2 evidence check, the browser scheduler, throttling off.
4. **Dispatch-first conductor:** milestone wake-ups, the model-call scheduler, the dispatch validators.
5. **Helpers v2** and `continue_helper`.
6. **Pipelining** (`then: item_scan`), anytime answers, L0 direct sources.
7. **Learning loop:** plan cache, T1 site extractors, site tools, orchestration statistics.
8. **Context engineering pass** (stable shared prefix, run-time tool subsets, restorable compression) and early
   dispatch, if step 0 supports them.
9. **Gate (section 5),** then retire the Multi pipeline, or keep it if the gate fails.

Simple baseline C exists after step 3. It is benchmarked then, before the heavier pieces are built.

## 7. Risks and open questions

- **Router limits** decide how wide the data plane can go. T0/T1 extraction keeps most scans model-free, which reduces this risk.
- **Embedded structured data varies by site.** Some major Indian shops may have little JSON-LD, so T1 extractors and T2
  carry those sites. Measure coverage per site.
- **Cached plans can be wrong.** The conductor confirms every instant dispatch, and speculation is read-only, so the
  worst case is wasted browser time.
- **Complexity creep** (Efficient Agents). Mitigated by arm C, the ablations and the kill criteria. Components that do
  not pay are deleted.
- **Bot detection** from parallel reads in the user's logged-in profile: per-site caps, delays, search-engine routes,
  and stopping on CAPTCHA.
- **Laptop memory and CPU:** the adaptive tab cap, and tab reuse.
- **Injection with an unsandboxed harness:** accepted by the user. Reduced structurally (3.11), not eliminated.
