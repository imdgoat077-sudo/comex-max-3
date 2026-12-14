/**
 * Deterministic Intent Classifier (<1 ms, zero LLM calls)
 *
 * Replaces the 1200ms 9Router LLM pre-call with deterministic routing/target extraction
 * aligned with services/execution_router.py, optionally verifying against /agent/route.
 */

const SITE_SHORTCUTS = {
  youtube: 'https://www.youtube.com',
  amazon: 'https://www.amazon.in',
  flipkart: 'https://www.flipkart.com',
  github: 'https://github.com',
  excalidraw: 'https://excalidraw.com',
  wikipedia: 'https://www.wikipedia.org',
  'google flights': 'https://www.google.com/travel/flights',
  google: 'https://www.google.com',
  reddit: 'https://www.reddit.com',
  linkedin: 'https://www.linkedin.com',
  arxiv: 'https://arxiv.org',
};

function extractTargetUrl(prompt) {
  const text = String(prompt || '').trim();
  if (!text) return null;
  const urlMatch = text.match(/https?:\/\/[^\s<>"']+/i);
  if (urlMatch) return urlMatch[0].replace(/[.,);'"]+$/, '');
  const domMatch = text.match(/\b([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|in|org|net|io|ai|dev|edu|gov|co(?:\.[a-z]{2})?))\b/i);
  if (domMatch) return `https://${domMatch[1].toLowerCase()}`;
  const low = text.toLowerCase();
  for (const [name, url] of Object.entries(SITE_SHORTCUTS)) {
    if (new RegExp(`\\b${name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`, 'i').test(low)) {
      return url;
    }
  }
  return null;
}

const VISIBLE_BROWSER_RE = /\b(open|go to|navigate to|visit|pull up|launch|show me|draw|play|book|buy|add to cart|fill)\b/i;
const RESEARCH_OVERRIDE_RE = /\b(find|search|compare|research|what is|latest|who|which|summarize|price of|gather|collect|fetch)\b/i;
const VISIBLE_CONTINUE_RE = /\b(and open|open it|pull up|go to|navigate to|draw|book|add to cart)\b/i;
const MULTI_ORIGIN_RE = /\b(compare|across|versus|vs\.?|between|both|cheapest across|best .* on .* and )\b/i;
const INTERACTIVE_WORKFLOW_RE = /\b(add to cart|checkout|check out|book|reserve|buy|purchase|fill(?: out| in)?|submit|sign in|sign up|log in|login|post|comment|reply|send|delete|upload|schedule|subscribe)\b/i;
const COMPARE_TARGET_RE = /\b(compare|versus|vs\.?|across)\b/i;
const EXTRACT_VERB_RE = /\b(extract|copy|list|read|export|get|collect|show|tell|find|summari[sz]e|who|which|what|compare|gather)\b/i;
const STRONG_OP_RE = /\b(enter|fill|tick|click|drag|rename|set|reorder|mark|accept|type|approve|archive)\b/i;
const TABLE_RE = /\b(tables?|standings|directory|attendance|transcript|fixtures|price list)\b/i;
const URL_ALL_RE = /https?:\/\/[^\s<>"']+/gi;

export function classifyIntentLocal(prompt) {
  const t0 = typeof performance !== 'undefined' ? performance.now() : Date.now();
  const clean = String(prompt || '').trim();
  if (!clean) {
    return { intent: 'research', confidence: 0.5, target: null, execution: 'typed', topology: 'A2', source: 'deterministic', latency_ms: 0 };
  }
  const low = clean.toLowerCase();
  const urlCount = (clean.match(URL_ALL_RE) || []).length;
  const interactive = INTERACTIVE_WORKFLOW_RE.test(low);
  const multiSignal = urlCount >= 2 || (
    (COMPARE_TARGET_RE.test(low) || (MULTI_ORIGIN_RE.test(low) && EXTRACT_VERB_RE.test(low))) && MULTI_ORIGIN_RE.test(low)
  );
  const isTableExtract = TABLE_RE.test(low) && EXTRACT_VERB_RE.test(low) && !STRONG_OP_RE.test(low) && !multiSignal;
  const multiSource = !isTableExtract && !interactive && !STRONG_OP_RE.test(low) && multiSignal;
  let visible = VISIBLE_BROWSER_RE.test(low);
  if (RESEARCH_OVERRIDE_RE.test(low) && !VISIBLE_CONTINUE_RE.test(low)) {
    visible = false;
  }
  const execution = multiSource ? 'program' : 'typed';
  const needsMultiAgent = Boolean(MULTI_ORIGIN_RE.test(low) && interactive && execution !== 'program');
  const topology = needsMultiAgent ? 'A3' : 'A2';
  const target = visible ? extractTargetUrl(clean) : null;
  const elapsed = (typeof performance !== 'undefined' ? performance.now() : Date.now()) - t0;
  return {
    intent: visible ? 'visible_browser_task' : 'research',
    confidence: (visible || target) ? Math.max(0.75, target ? 0.9 : 0.8) : (multiSource ? 0.83 : 0.8),
    target,
    execution,
    topology,
    source: 'deterministic',
    latency_ms: Math.round(elapsed * 1000) / 1000,
  };
}

export async function classifyIntent(prompt) {
  return classifyIntentLocal(prompt);
}
