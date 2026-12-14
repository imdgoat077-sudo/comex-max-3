/**
 * Bounded pool selection for attached-offscreen worker WebContentsViews.
 *
 * Chromium suspends rAF and heavily throttles timers (~1 s) on detached / hidden
 * WebContentsViews (`setVisible(false)`). Keeping active worker views attached
 * offscreen with `setVisible(true)` and `backgroundThrottling: false` eliminates
 * throttling, while capping live offscreen views avoids unbounded compositor cost.
 */

export const DEFAULT_MAX_OFFSCREEN_VIEWS = 6;
export const HARD_MAX_OFFSCREEN_VIEWS = 8;

export function parseMaxOffscreenViews(raw = process.env.COMEX_MAX_OFFSCREEN_VIEWS) {
  if (raw === undefined || raw === null || String(raw).trim() === '') {
    return DEFAULT_MAX_OFFSCREEN_VIEWS;
  }
  const n = Number.parseInt(String(raw), 10);
  if (!Number.isFinite(n)) return DEFAULT_MAX_OFFSCREEN_VIEWS;
  return Math.max(0, Math.min(HARD_MAX_OFFSCREEN_VIEWS, n));
}

/**
 * Select up to `limit` background tab IDs that should remain attached offscreen
 * with background throttling disabled.
 *
 * Currently `working` worker tabs are prioritized over recently active ones,
 * and `recentOrder` (most-recent last or explicit LRU list) breaks ties.
 */
export function selectOffscreenWorkerIds({
  activeTabId = null,
  tabOrder = [],
  recentOrder = [],
  isEligible,
  isWorking = () => false,
  limit = DEFAULT_MAX_OFFSCREEN_VIEWS,
}) {
  const cap = Math.max(0, Math.min(HARD_MAX_OFFSCREEN_VIEWS, Number(limit) || 0));
  if (cap === 0) return [];

  const seen = new Set();
  const candidates = [];
  // Most-recently-used first from recentOrder (tail -> head), then remaining tabOrder
  for (let i = recentOrder.length - 1; i >= 0; i -= 1) {
    const id = recentOrder[i];
    if (!id || id === activeTabId || seen.has(id)) continue;
    seen.add(id);
    if (isEligible(id)) candidates.push(id);
  }
  for (let i = tabOrder.length - 1; i >= 0; i -= 1) {
    const id = tabOrder[i];
    if (!id || id === activeTabId || seen.has(id)) continue;
    seen.add(id);
    if (isEligible(id)) candidates.push(id);
  }

  const working = [];
  const resting = [];
  for (const id of candidates) {
    if (isWorking(id)) working.push(id);
    else resting.push(id);
  }
  return [...working, ...resting].slice(0, cap);
}
