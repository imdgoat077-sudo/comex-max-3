# 03 UI work orders (U-tasks)

The style rules are in the README, §2 rule 11. Read them before every task.
- **Tokens:** `src/index.css`: `--surface-0..3`, `--line`, `--line-strong`, `--text-1..3`, `--accent`, `--accent-soft`,
  `--status-run`, `--status-ok`, `--status-err`, `--radius-xs..lg`, `--text-xs..xl`, `--ease-out`, `--font-mono`.
- No new colours, no gradients, no shadows other than `--shadow-pop` for popovers.

Review every visual change with `scripts/ui_preview.py` scenes (U-PV) before committing. Attach the contact sheets'
paths in the phase report.

---

## U0 The run state reducer (used by every conductor component)

**File:** `src/agents/runReducer.js`. Pure; no React.
**Test:** `src/agents/runReducer.test.mjs` (`node --test`).

```js
export const initialRun = (runId, startedAt) => ({
  runId, phase: 'starting',            // starting | planning | working | writing | done | partial | stopped | failed
  startedAt, endedAt: null, firstRowAt: null, firstWordsAt: null, seq: -1,
  teamMode: 'auto', fromCache: false,
  plan: null,                          // {goal, deliverable:{kind,fields,count}, branches:[{id,kind,label,targets_count,role}], warnings:[]}
  lead: { step: null, history: [] },   // history: plain labels, last 30
  branches: {},                        // id → {id, kind, label, status, progress:{done,total}, tabIds:[], stopReason, where, error, speculative, startedAt, endedAt}
  items: {}, itemOrder: [],            // item_id → {item_id, name, rank, values:{field:{value, display, verified, reason, site, url, quoteShort, lane, kind, updatedAfterAnswer}}}
  coverage: null, conflicts: [],
  verdict: '', verdictFinal: false,
  approval: null,                      // {approvalId, question, actionSummary, tabId, stopPoint, expiresAt, state:'pending'|'approved'|'declined'|'expired'}
  milestones: [],
  done: null,                          // the C10 payload
});
export function reduceRun(state, eventName, data) { /* … */ }
export function runFromStored(meta) { /* rebuild from stored message meta (C10) */ }
```

**Rules:**
1. Ignore any event whose `run_id !== state.runId` (I7) or whose `seq <= state.seq` (duplicates).
   Otherwise set `state.seq = data.seq`.
2. **Phase changes:**
   - `plan` → `working`; `run_started` → `planning`;
   - the first `answer_delta` → `writing`;
   - `done` → `done`, `partial`, `stopped` or `failed`. It is `partial` if any branch ended `partial` or `blocked` and
     `success` is true.
3. `rows` merges items by `item_id`. Values merge by field. After the first `answer_delta`, a changed value gets
   `updatedAfterAnswer = true`. The first row ever sets `firstRowAt`.
4. `answer_reset` clears `verdict` (back to `working`).
5. `done` sets `verdict = data.verdict`, `verdictFinal = true`, and `endedAt`. Branches still marked running become
   `cancelled` (as `settleAgents` does today).
6. `itemOrder` is sorted by `rank`, then first seen. It does not re-sort on later updates, so the table does not jump.

**Tests:** one per event; plus:
- the stale-run event is ignored;
- a duplicate `seq` is ignored;
- `answer_reset`;
- `updatedAfterAnswer`;
- `runFromStored` round trip.

---

## U1 Phase P1 (stop the bleeding)

### U1.1 Follow-ups about the open tab go to the single agent, in Multi mode too
- **File:** `src/components/Chat/ChatDrawer.jsx: handleSend` (1112).
- **Rule:**
  1. Before `runMultiAgent`, test the text against
     `/\b(here|this (page|tab|sheet|site|form)|that (sheet|page|tab|one)|the sheet|it)\b/i`, together with:
     the conversation's last assistant message ran in this group, **or** the active tab is not a launchpad.
  2. If it matches, call `runSingleAgent(gid, text, intent, conversation)`.
  3. Mark the message with the note `Worked in this tab, because the request is about it.` (a quiet note under the
     reply, `--text-3`).
- **Test:** extract the predicate as `refersToOpenTab(text, ctx)` in `src/agents/routing.js`; `src/agents/routing.test.mjs` covers 12 phrases (6 yes, 6 no).
- **Commit:** `fix(chat): requests about the open tab run in that tab, even in Multi mode`

---

## U2 Phase P2 (plumbing; no visible change unless the setting is on)

### U2.1 The orchestration setting
- **File:** `ChatDrawer.jsx`, Memory > Settings (`brainSection === 'settings'`, about 1624).
- **UI:** a radio group, titled "Orchestration":
  - "Current (Single and Multi)";
  - "Conductor (preview): one lead agent that reads in parallel and checks every value".

  Stored in localStorage `comex.orchestration` (`'current' | 'conductor'`), read with try/catch; default `'current'`.
- **Commit:** `feat(chat): setting to try the conductor`

### U2.2 conductorClient
- **File:** `src/agents/conductorClient.js`.
  ```js
  export function streamConductor(payload, { onEvent, onError, onEnd, signal })  // returns unsubscribe
  // Uses window.nexusNative.agent.conductorStream when present (Electron), else fetch(`${AGENT_SERVICE}/agent/conductor/stream`).
  // Parses SSE frames ("event:" / "data:") across chunk boundaries; calls onEvent(name, data) per frame.
  export async function stopConductor(taskId)            // POST /agent/conductor/stop
  export async function answerApproval(runId, approvalId, approved)   // POST /agent/conductor/approve
  export async function stopBranch(runId, branchId)      // POST /agent/conductor/branch/{id}/stop
  ```
- **Test:** `src/agents/conductorClient.test.mjs`: the SSE parser handles frames split mid-line and mid-JSON, and multiple frames per chunk.
- **Commit:** `feat(chat): conductor stream client`

### U2.3 The reducer (U0)
- **Commit:** `feat(chat): conductor run state reducer`

---

## U3 Phase P3

### U3.1 WorkspaceTable v1
- **File:** `src/components/Chat/run/WorkspaceTable.jsx`, `run.css`.
- **Props:** `{ fields, items, itemOrder, conflicts, live, onOpenUrl }`.
- **Rendering:**
  - **Container:** `.ws-table`, a rectangle, 1 px `--line` border, `--radius-md`, `--surface-1` background.
    Maximum height 360 px with internal scroll; the header row is sticky.
  - **Columns:** `fields` in order (titles: sentence case of the field name: `price` → "Price", `reviews` →
    "Reviews"), plus a final "Source" column (the site of the item's first verified value).
  - **Verified value:** `--text-1`; the text is a button-like link (`onOpenUrl(url)`), underline on hover only.
  - **Unverified value:** the text "not shown" in `--text-3`, italic off, with `title` = the reason in plain words
    (§U-COPY).
  - **Metadata only:** the value in `--text-2`, plus a small "page data" tag (`--text-xs`, a hairline box) and the
    tooltip "From the page's hidden product data; not visible on the page".
  - **Conflict:** under the value, `--text-xs` `--status-run` text "2 sources differ", which opens the
    EvidencePopover listing both.
  - **Updated after answer:** a leading 2 px `--accent` bar on the cell, plus the tooltip "Updated after the answer".
  - **New rows** appear with one 160 ms opacity fade (none under reduced motion). No per-cell animation, no shimmer.
- **Sorting:**
  - by clicking a header (`aria-sort`); numbers sort numerically by `value`, text sorts by locale;
  - the default order is `rank`;
  - "not shown" values sort last.
- **Copy:** a header button "Copy" copies a Markdown table (verified values only; "not shown" kept as text). Its
  menu offers "Copy as CSV".
- **Accessibility:**
  - `<table>` with `<caption class="sr-only">Results</caption>`;
  - focusable cells for values with popovers;
  - Enter or Space opens the popover; Esc closes it.
- **Performance:**
  - `React.memo` per row, keyed by `item_id`;
  - the parent receives at most one update per animation frame (batch the reducer dispatches in `ConductorMessage`
    with `requestAnimationFrame`).
- **Tests:** a Playwright scene in `ui_preview.py` (U-PV `table_filling`); and a unit test for the sorting helper
  `src/components/Chat/run/sortRows.test.mjs`.
- **Commit:** `feat(chat): live results table with sources and "not shown" values`

### U3.2 Reader tabs in the tab strip
- **Files:** `src/components/Chrome/TabStrip.jsx`, `TabStrip.css`.
- **Rule:** inside a group segment, a run of 2 or more consecutive tabs with `agentRole === 'reader'` renders as one
  `ReaderChip` instead of individual tabs.
  - **Chip content:** an open-book glyph (lucide `BookOpen`, 12 px, `--text-2`), the text "Reading 3 pages", and a
    progress hairline (`--status-run` while any is working).
  - **Click:** toggles local expansion; expanded, the readers show as normal tabs with the `BookOpen` badge.
  - **Hover card:** lists the readers' sites and steps (reuses the existing agent hover card in App.jsx: pass
    `role` and `step`).
  - **A single reader tab** shows as a normal tab with the `BookOpen` badge.
- **Keyboard:** the chip is focusable; Enter expands it; arrow keys move between tabs as today.
- **Tests:** `src/components/Chrome/readerRuns.test.mjs` for the pure grouping function `groupReaderRuns(tabs)`.
- **Commit:** `feat(tabs): reader tabs fold into one quiet chip`

---

## U4 Phase P4

### U4.1 ConductorMessage
- **File:** `src/components/Chat/run/ConductorMessage.jsx`.
- **Props:** `{ msg, onOpenTab, onOpenUrl, onStop, onStopBranch, onApprove, animation }`.
- **Layout, top to bottom:**
  1. TeamPanel;
  2. PlanLine;
  3. ApprovalCard, if there is an approval;
  4. WorkspaceTable, if `deliverable.kind === 'table'` or any items exist;
  5. Verdict;
  6. CoverageFooter;
  7. the existing footer (copy, time).
- **Integration in ChatDrawer:**
  - `handleSend`: if `orchestration === 'conductor'`, call `runConductor(gid, text, conversation)`. The Single/Multi
    switch is hidden and replaced by ModeControl (U4.3).
  - `runConductor`:
    - is a copy of `runSingleAgent`'s structure (beginRun, the placeholder message `kind: 'conductor'`, endRun);
    - streams with `streamConductor`;
    - on each event: `msg.run = reduceRun(msg.run, name, data)` (batched per animation frame);
    - marks the user's tab as working (`markAgentTab`) while the lead acts in it (when a `self` branch is running);
    - on `done`: `tidyAgentTabs(agent_tab_ids.filter(id => !keep.has(id)), keep_tab_ids[0])`.
  - `stopRun`: for conductor runs, `stopConductor(taskId)`.
  - `renderMessage`: `msg.kind === 'conductor'` → `<ConductorMessage …/>`.
  - `toUiMessage` (restore): `m.kind === 'conductor'` → `{kind: 'conductor', run: runFromStored(m.meta)}`.
- **Commit:** `feat(chat): conductor messages (team, plan, table, verdict, coverage)`

### U4.2 TeamPanel
- **File:** `run/TeamPanel.jsx`.
- **Header** (a button that toggles expansion; collapses automatically 1.7 s after done, as `RunPanel` does):
  - **left:** `SwarmOrbit` with `agents` = lead (always) + helpers + readers (at most 8 dots; a reader dot is
    rendered smaller with `role: 'reader'`). Extend `SwarmOrbit` to accept `role`, with the default size for others.
    **Do not change `SwarmStage`.** If the user picked "Scene" in settings, render `SwarmStage` with lead plus helpers
    only (readers are left out, to keep the scene's look).
  - **headline:** `ShimmerLabel` while live (the text per §U-COPY), plain text when finished;
  - **right:** elapsed time (`formatDuration`), and after the first row the small `--text-3` text "first result in 3.4 s".
- **Rows** (an ordered list, when expanded):
  - **Lead:** the `OrbitMark` (16 px) while running, otherwise the status icon; the text "Lead"; one line of the
    current step (`ShimmerLabel`); no history list (history goes in the steps toggle under the message, as today).
  - **Readers** (if any scan branch exists): one row "Readers".
    - Summary: "Reading 3 sites · 2 done · 1 blocked".
    - Expandable to one row per scan branch: site or label, status, progress "4 of 5 pages", the reason if blocked
      ("CAPTCHA on amazon.in, used DuckDuckGo instead"), and an open-tab button for its first tab.
  - **Helpers:** one row each: the task (one line, ellipsis), the current step, the status, the time, an open-tab
    button, a stop button (the small square icon, `aria-label` "Stop this helper"). For finished helpers: "Continue in
    this tab" (U6.1).
  - **Direct sources:** one row "Sources" ("OpenAlex · arXiv: 18 records").
- **Status icons:** reuse `StatusIcon` (it exists in ChatDrawer: move it to `run/StatusIcon.jsx` and import it in both places).
- **Commit:** `feat(chat): team panel for lead, readers and helpers`

### U4.3 ModeControl
- **File:** `src/components/Chat/ModeControl.jsx`.
- **What:** it replaces the existing `.mode-switch` markup only when orchestration is `conductor`. It reuses the same
  CSS classes and the sliding indicator (`--idx`), with three options.
- **Labels:** "Auto", "Solo", "Team". `title` hints per §U-COPY. `role="radiogroup"`, arrow keys.
- **Persistence:** per group in `threads[gid].teamMode`, default "auto". Sent as `team_mode`.
- **Composer placeholder:** auto: "Ask, compare or do something on the web"; solo: "Ask about this page, or tell
  Comex what to do"; team: "Describe a task to split across readers and helpers".
- **Commit:** `feat(chat): Auto / Solo / Team control for conductor runs`

### U4.4 PlanLine
- **File:** `run/PlanLine.jsx`.
- **What:** one quiet line (`--text-2`, `--text-sm`) after the `plan` event, generated from the plan (§U-COPY).
  Followed by "· started from a saved plan" when `fromCache`. Warnings from dispatch are not shown to the user (they
  are for the model).
- **Commit:** with U4.2.

### U4.5 Verdict and CoverageFooter
- **Verdict:**
  - `MarkdownRenderer` of `run.verdict`;
  - while `phase === 'working'` and the verdict is empty, show nothing below the table: the headline already says
    what is happening;
  - while writing, text appears as it streams (no caret, no typing animation);
  - when `answer_reset` arrives, the text clears quietly.
- **CoverageFooter** (`run/CoverageFooter.jsx`):
  - one line `--text-3`: "8 items · 31 of 32 values checked · 3 sites · 1 not shown";
  - a disclosure "What's missing" that lists the "Missing" entries (built from coverage) and the conflicts;
  - hidden when there are no items.
- **Commit:** `feat(chat): streamed verdict and coverage line`

### U4.6 Restore
On reopening a chat, conductor messages render from stored meta. The table and team are complete, the phase is
final, and the orbit is static. Test with a U-PV `restore` scene.

---

## U5 Phase P5

### U5.1 Helper rows (in TeamPanel)
- **Finished-helper statuses:** "Done", "Stopped at sign-in on flipkart.com", "Blocked: CAPTCHA", "Didn't finish:
  <first sentence of the error>".
- **The `where` URL** is a link that opens the tab.

### U5.2 ApprovalCard v2
- **File:** `run/ApprovalCard.jsx`. A rectangle with a 1 px `--status-run` left border; no fill colour.
- **Text:**
  - first line: the question in `--text-1`;
  - second line, `--text-2`: the action summary;
  - third line, `--text-3`: "Stops before sign-in and payment. Uses the tab: <title>".
- **Buttons:** "Approve" (primary), "Decline" (secondary). An expiry countdown in `--text-3` ("Waiting 4:52").
- **States:** approved ("Approved: carrying it out"), declined ("Declined: nothing was done"), expired ("No answer in
  time: nothing was done").
- **Calls:** `answerApproval(runId, approvalId, approved)`.
- **Commit:** `feat(chat): approval card for conductor actions`

---

## U6 Phase P6

### U6.1 Continue in this tab
On a finished helper row: a text button "Continue in this tab". It opens a small inline input ("What should it do
next?"). Submitting sends a normal chat message prefixed with `@<branch_id>`. The conductor prompt explains that
`@id` means `continue_helper`; the backend parses it in turn 0 and adds `[USER ASKS TO CONTINUE <id>: <text>]` to the
first message.
- **Commit:** `feat(chat): continue a helper's work in its tab`

---

## U7 Phase P7

### U7.1 Updated markers and lane labels
- The cell bar and tooltip from U3.1 ("Updated after the answer") are activated.
- **EvidencePopover** (`run/EvidencePopover.jsx`):
  - the quote in a block (`--surface-2`, `--radius-sm`, `--text-sm`);
  - the page title and site as a link;
  - the lane label ("Read from the page" | "From the page's product data" | "From the OpenAlex API" | "Reported by a helper");
  - "Checked 12:41";
  - `--shadow-pop`; anchored to the cell; flips to stay inside the drawer.
- **Commit:** `feat(chat): evidence popover and updated-value marker`

---

## U8 Phase P8

### U8.1 Saved-plan note
PlanLine suffix (U4.4), plus the TeamPanel headline during speculation: "Starting from a saved plan".

### U8.2 Memory > Site tools and Plans
- **File:** `src/components/Memory/SiteTools.jsx`, plus two entries in the Memory section list (`brainSection`
  values `'site_tools'` and `'plans'`).
- **Site tools list:** rows of site · kind ("Search address", "List reader", "Item reader") · status ("Trying out",
  "In use", "Retired") · "Worked 5 of 6 times" · last used · Delete (with confirm).
  - **Empty state:** "Nothing learned yet. When Comex searches a site or reads its lists the same way twice, it saves
    a shortcut here, and uses it only after it has checked that it works."
- **Plans list:** shape (for example "Compare on amazon.in, flipkart.com: name, price, rating"), "Used 7 times, good
  6", last used, Delete.
- **Data:** `GET /agent/conductor/site-tools`, `GET /agent/conductor/plans`, `DELETE …`.
- **Commit:** `feat(memory): show and delete learned site tools and saved plans`

---

## §U-COPY: exact strings

| Where | Condition | Text |
|---|---|---|
| Headline | `starting` | "Reading your request" |
| | `planning` with speculation | "Starting from a saved plan" |
| | `working`, only a self branch | the lead's step label |
| | `working`, readers and/or helpers | "Reading {n} sites" / "Reading {n} sites · {h} helpers working" / "{h} helpers working" |
| | `writing` | "Writing the answer" |
| | `done` | "Done in {t}" |
| | `partial` | "Done in {t} · {k} parts incomplete" |
| | `stopped` | "Stopped" |
| | `failed` | "Didn't finish" |
| Readers summary | | "Reading {n} sites · {d} done · {b} blocked" (omit zero parts) |
| PlanLine | table | "Plan: read {sites} and compare {fields}" (sites: up to 3 names, then "+{n} more"; fields joined with commas and "and") |
| | answer | "Plan: {goal}" |
| | action | "Plan: {goal}, then stop before sign-in or payment" |
| Not-shown tooltip | `quote_not_on_page` | "The value could not be found on the page" |
| | `value_not_in_quote` | "The page text did not contain this value" |
| | `unparseable` / `ambiguous` | "The page showed this unclearly" |
| | `no_quote` | "No page text was given for it" |
| | `page_not_captured` | "The page could not be checked" |
| Mode hints | Auto | "Comex decides when to read in parallel" |
| | Solo | "One agent, in this tab" |
| | Team | "Parallel readers and helpers when they help" |
| Coverage | | "{i} items · {v} of {t} values checked · {s} sites · {n} not shown" |
| Blocked reasons | CAPTCHA | "{site} asked for a CAPTCHA; used {fallback} instead" or "{site} asked for a CAPTCHA" |
| | slow | "{site} took too long to answer" |
| | sign-in | "{site} needs you to sign in" |

Never "Working…", never emoji, never exclamation marks.

## §U-MOTION

| Element | Motion |
|---|---|
| Orbit and shimmer | as today (`LiveStage.jsx`) |
| New table row | opacity 0 → 1, 160 ms, `--ease-out` |
| TeamPanel collapse after done | the height transition that exists for `RunPanel` |
| Popover | opacity and 4 px translate, 120 ms |

Reduced motion: every one of these is disabled, and the orbit becomes a static `StatusIcon`.

## U-PV Preview scenes (`scripts/ui_preview.py`)

- Add a protocol-2 mock: the mock backend serves `/agent/conductor/stream` from scripted event lists in
  `scripts/ui_preview_conductor.py` (a new module imported by `ui_preview.py`).
- **Scenes:**

  | Scene | Content |
  |---|---|
  | `c_team_working` | lead plus 3 readers (1 blocked) plus 1 helper |
  | `c_table_filling` | rows arriving over 3 s |
  | `c_verdict_streaming` | |
  | `c_done` | |
  | `c_partial` | |
  | `c_approval` | |
  | `c_restore` | |
  | `c_reduce` | any scene with `--reduce` |

- Capture filmstrips (`--only c_*`) and contact sheets, as the existing scenes do.
- The safety rules of the script stay: it never submits to a real backend.
