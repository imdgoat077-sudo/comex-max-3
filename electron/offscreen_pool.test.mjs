import test from 'node:test';
import assert from 'node:assert/strict';

import {
  DEFAULT_MAX_OFFSCREEN_VIEWS,
  HARD_MAX_OFFSCREEN_VIEWS,
  parseMaxOffscreenViews,
  selectOffscreenWorkerIds,
} from './offscreen_pool.js';

test('parseMaxOffscreenViews clamps between 0 and HARD_MAX_OFFSCREEN_VIEWS', () => {
  assert.equal(parseMaxOffscreenViews(undefined), DEFAULT_MAX_OFFSCREEN_VIEWS);
  assert.equal(parseMaxOffscreenViews('4'), 4);
  assert.equal(parseMaxOffscreenViews('0'), 0);
  assert.equal(parseMaxOffscreenViews('-5'), 0);
  assert.equal(parseMaxOffscreenViews('99'), HARD_MAX_OFFSCREEN_VIEWS);
  assert.equal(parseMaxOffscreenViews('abc'), DEFAULT_MAX_OFFSCREEN_VIEWS);
});

test('selectOffscreenWorkerIds prioritizes working tabs and excludes active/ineligible tabs', () => {
  const working = new Set(['t2', 't5']);
  const eligible = new Set(['t1', 't2', 't3', 't4', 't5', 't6']);
  const selected = selectOffscreenWorkerIds({
    activeTabId: 't1',
    tabOrder: ['t1', 't2', 't3', 't4', 't5', 't6', 't7'],
    recentOrder: ['t4', 't3'],
    isEligible: (id) => eligible.has(id),
    isWorking: (id) => working.has(id),
    limit: 4,
  });
  assert.equal(selected.length, 4);
  assert.ok(!selected.includes('t1'), 'active tab must not be in offscreen pool');
  assert.ok(!selected.includes('t7'), 'ineligible tab must be excluded');
  assert.deepEqual(selected.slice(0, 2).sort(), ['t2', 't5']);
});

test('selectOffscreenWorkerIds enforces 8-view hard ceiling and LRU order', () => {
  const ids = Array.from({ length: 12 }, (_, i) => `w${i + 1}`);
  const selected = selectOffscreenWorkerIds({
    activeTabId: 'main',
    tabOrder: ids,
    recentOrder: ['w1', 'w2', 'w3'],
    isEligible: () => true,
    isWorking: () => false,
    limit: 20,
  });
  assert.equal(selected.length, 8);
  assert.deepEqual(selected.slice(0, 3), ['w3', 'w2', 'w1']);
});
