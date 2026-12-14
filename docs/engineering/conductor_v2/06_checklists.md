# 06 Checklists, phase report template, definition of done

- Tick boxes in this file as tasks land; it is the single progress tracker.
- A box is ticked only when the task's tests pass, and its live check passed (where one is listed).

## Per-commit checklist (every commit)

- [ ] The tests for the task were written first and seen failing (when the work order lists tests).
- [ ] The touched test files pass, then the full suite: `.venv/bin/pytest -q`.
- [ ] `npm run test:electron`, `node --test src/**/*.test.mjs`, `npx vite build` (when JS changed).
- [ ] No secret values in code, logs, fixtures or reports.
- [ ] The user's ports (5173 / 8000 / 9222) were never touched.
- [ ] The commit message follows the work order and ends with the Co-Authored-By line.

## Phase checklists

**P0 Measure**
- [ ] P0.1 router probe
- [ ] P0.2 background throttling
- [ ] P0.3 baselines A, B
- [ ] P0.4 report (concurrency, `tool_choice`, argument streaming, cached tokens, throttling, model variant)

**P1 Stop the bleeding**
- [ ] P1.1 direct actions in the user's tab (live)
- [ ] U1.1 follow-ups about the open tab
- [ ] P1.3 no empty reply
- [ ] P1.4 harness navigations recorded (live)
- [ ] P1.5 budgets by depth
- [ ] P1.6 root cause of the 60 s stop
- [ ] P1.7 throttling off (if P0 says so)
- [ ] P1.8 report

**P2 Foundations**
- [ ] P2.1 fakes
- [ ] P2.2 characterisation
- [ ] P2.3 loop refactor (snapshots unchanged)
- [ ] P2.4 config
- [ ] P2.5 model gate (all call sites listed)
- [ ] P2.6 evidence (every C5 vector)
- [ ] P2.7 workspace
- [ ] P2.8 digest
- [ ] P2.9 protocol
- [ ] P2.10 endpoint parity (live)
- [ ] P2.11 Electron bridge
- [ ] U2.1 setting
- [ ] U2.2 client
- [ ] U2.3 reducer

**P3 Scan lane**
- [ ] P3.1 agent_tabs
- [ ] P3.2 reader tabs in Electron
- [ ] P3.3 reader permissions (I3)
- [ ] P3.4 wait_readable
- [ ] P3.5 browser scheduler (I4, I6)
- [ ] P3.6 T0
- [ ] P3.7 T2 (I2)
- [ ] P3.8 scan
- [ ] P3.9 scan tool (arm C)
- [ ] P3.10 fixtures
- [ ] U3.1 table
- [ ] U3.2 reader chip
- [ ] P3.12 live checks and arm C checkpoint

**P4 Conductor**
- [ ] P4.1 runtime (I6, I7, I9)
- [ ] P4.2 dispatch
- [ ] P4.3 milestones (I1)
- [ ] P4.4 loop integration
- [ ] P4.5 tools
- [ ] P4.6 serial-collapse hint
- [ ] P4.7 streaming verdict
- [ ] P4.8 done payload and tidy
- [ ] U4.1 ConductorMessage
- [ ] U4.2 TeamPanel
- [ ] U4.3 ModeControl
- [ ] U4.4 PlanLine
- [ ] U4.5 Verdict and coverage
- [ ] U4.6 restore
- [ ] P4.10 live checks and checkpoint

**P5 Helpers v2**
- [ ] P5.1 move
- [ ] P5.2 helper branches
- [ ] P5.3 last-helper rule
- [ ] P5.4 ask_user (I11)
- [ ] U5.1 helper rows
- [ ] U5.2 ApprovalCard
- [ ] P5.6 live checks

**P6 Handoff**
- [ ] P6.1 resumable loop
- [ ] P6.2 continue_helper, and no authority from a tab switch
- [ ] U6.1 continue button

**P7 Overlap**
- [ ] P7.1 item scans
- [ ] P7.2 anytime answer
- [ ] P7.3 direct sources
- [ ] P7.4 concurrent read-only calls
- [ ] P7.5 early dispatch (if P0 allows)
- [ ] U7.1 popover and markers
- [ ] P7.7 checkpoint

**P8 Turn 0 and learning**
- [ ] P8.1 shape (40 prompts)
- [ ] P8.2 plan cache (I5)
- [ ] P8.3 speculation (I5)
- [ ] P8.4 search templates
- [ ] P8.5 T1 extractors
- [ ] P8.6 fast-path decision recorded
- [ ] P8.7 stats
- [ ] U8.1 saved-plan note
- [ ] U8.2 Memory views

**P9 Context**
- [ ] P9.1 stable prefix
- [ ] P9.2 role gate
- [ ] P9.3 compaction
- [ ] P9.4 recitation
- [ ] P9.5 cache metrics
- [ ] checkpoint

**P10 Gate**
- [ ] P10.1 series
- [ ] P10.2 report and decision
- [ ] P10.3 rollout, or P10.4 fixes

## Invariant coverage

| ID | Invariant | Test (file :: name) |
|---|---|---|
| I1 | No model call while waiting | `test_conductor_milestones.py :: test_no_model_call_while_waiting` |
| I2 | Shown facts are verified | `test_conductor_extract_t2.py :: test_hallucinated_quote_is_not_verified`, `test_conductor_digest.py :: test_unverified_values_never_in_digest` |
| I3 | Readers are read-only | `test_conductor_reader_permissions.py` |
| I4 | Tab caps | `test_conductor_browser_scheduler.py :: test_global_cap_under_burst_of_50` |
| I5 | No private speculation | `test_conductor_plan_cache.py :: test_personal_never_speculates`, `test_speculation_url_uses_only_query` |
| I6 | Stop within 2 s, no leaked leases | `test_conductor_browser_scheduler.py :: test_cancel_releases_all_leases_within_2s`, `test_conductor_runtime.py :: test_stop_terminates_all_within_2s` |
| I7 | No late events | `test_conductor_runtime.py :: test_late_events_after_done_are_dropped`, reducer test |
| I8 | Idempotent writes | `test_conductor_workspace.py :: test_upsert_value_is_idempotent` |
| I9 | Branches end terminal | `test_conductor_runtime.py :: test_stop_terminates_all_within_2s`, `test_restart_closes_open_branches` |
| I10 | User tab only by the lead | `test_conductor_loop.py :: test_only_self_branch_touches_user_tab` (add in P4.4) |
| I11 | Approval for unspelled actions | `test_conductor_approval.py` |
| I12 | Never an empty reply | `test_conductor_p1.py :: test_empty_final_reply_becomes_progress_report`, `test_conductor_helpers.py :: test_no_block_is_partial` |

## Phase report template (`benchmarks/conductor/reports/P<n>.md`)

```markdown
# P<n> report — <date>, commit <sha>, branch feature/conductor-v2

## Done
- <task id>: <one line> — tests: <files>, live: <yes/no + what was observed>

## Not done / changed from the plan
- <task id>: <why>

## Live checks (isolated stack; router state at the time: <ok / which errors>)
| Check | Result | Evidence (file) |

## Measurements (if any)
| Metric | Value | Raw file |

## Open issues and risks
- …

## Next
- …
```

## Definition of done (v2 implemented)

- [ ] All phase checklists are ticked, with reports P0–P10.
- [ ] I1–I12 are tested and pass. The full suite, the Electron tests and the build are green.
- [ ] The gate passed (E7) and is written up with raw files. Components that failed kill criteria are removed.
- [ ] The UI default is the conductor (Auto). The old pipeline is retired after 2 weeks, or kept with a written reason.
- [ ] `CLAUDE.md` describes the conductor architecture: the endpoint, the lanes, the workspace, the events and the settings.
- [ ] Nothing pushed to GitHub unless the user asked. If they asked: a comex-9 snapshot commit, following the
      publishing rules in the project memory (scrub the token, leave out the Comet extracted-source files and
      `antigravity-accounts.json`, scan for the `.env` values).
