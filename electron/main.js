import { app, BrowserWindow, shell, WebContentsView, ipcMain } from 'electron';
import path from 'path';
import fs from 'fs';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Securely load .env into process.env if COMEX_INTERNAL_APP_TOKEN is not already set
function loadEnvFile() {
  if (process.env.COMEX_INTERNAL_APP_TOKEN) return;
  try {
    const envPath = path.join(__dirname, '../.env');
    if (fs.existsSync(envPath)) {
      const content = fs.readFileSync(envPath, 'utf8');
      for (const line of content.split('\n')) {
        const trimmed = line.trim();
        if (!trimmed || trimmed.startsWith('#')) continue;
        const eqIdx = trimmed.indexOf('=');
        if (eqIdx !== -1) {
          const key = trimmed.slice(0, eqIdx).trim();
          const val = trimmed.slice(eqIdx + 1).trim();
          if (!process.env[key]) {
            process.env[key] = val;
          }
        }
      }
    }
  } catch (err) {
    console.warn('[SECURITY] Could not read .env file in main process:', err.message);
  }
}
loadEnvFile();

const internalAppToken = process.env.COMEX_INTERNAL_APP_TOKEN || null;
if (!internalAppToken) {
  console.warn('[SECURITY] COMEX_INTERNAL_APP_TOKEN is not configured! Main-process proxy will fail closed.');
}

function isAuthorizedSender(event) {
  if (!mainWindow || mainWindow.isDestroyed()) return false;
  if (!event || !event.senderFrame || event.senderFrame !== mainWindow.webContents.mainFrame) {
    console.warn('[SECURITY] Privileged IPC invocation rejected: unauthorized sender frame');
    return false;
  }
  return true;
}

function isSafeNavigationUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== 'string') return false;
  const url = rawUrl.trim();
  if (url === 'comex://launchpad' || url === 'nexus://launchpad' || url === 'about:blank') return true;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    const port = parsed.port ? parseInt(parsed.port, 10) : (parsed.protocol === 'https:' ? 443 : 80);
    if ([9222, 8000, 20128].includes(port)) {
      console.warn(`[SECURITY] Blocked navigation attempt to internal sensitive port ${port}: ${url}`);
      return false;
    }
    return true;
  } catch {
    return false;
  }
}

// Enable Chrome DevTools Protocol so Playwright can attach to this browser.
// COMEX_CDP_PORT / COMEX_USER_DATA let a second, isolated instance run beside the normal app (benchmarks and tests).
// Unset, behaviour is unchanged: port 9222 and the default profile.
app.commandLine.appendSwitch('remote-debugging-port', process.env.COMEX_CDP_PORT || '9222');
if (process.env.COMEX_USER_DATA) app.setPath('userData', process.env.COMEX_USER_DATA);

let mainWindow;
const isVisualCursorEnabled = process.env.VISUAL_CURSOR_ENABLED !== 'false';
let cursorWindow = null;

function resetVisualCursor() {
  if (cursorWindow && !cursorWindow.isDestroyed()) {
    cursorWindow.webContents.send('cursor-reset');
  }
}
const views = new Map(); // tabId -> WebContentsView
const hiddenAgentViews = new Map(); // POC-only hidden browser-use views
let activeTabId = null;
let currentBounds = { x: 0, y: 0, width: 0, height: 0, isHidden: true };

function getNavState(webContents) {
  const history = webContents.navigationHistory;
  if (history && typeof history.canGoBack === 'function') {
    return {
      canGoBack: history.canGoBack(),
      canGoForward: history.canGoForward(),
    };
  }
  return {
    canGoBack: typeof webContents.canGoBack === 'function' ? webContents.canGoBack() : false,
    canGoForward: typeof webContents.canGoForward === 'function' ? webContents.canGoForward() : false,
  };
}

function goBack(webContents) {
  const history = webContents.navigationHistory;
  if (history && typeof history.goBack === 'function') {
    if (history.canGoBack()) history.goBack();
    return;
  }
  if (typeof webContents.canGoBack === 'function' && webContents.canGoBack()) {
    webContents.goBack();
  }
}

function goForward(webContents) {
  const history = webContents.navigationHistory;
  if (history && typeof history.goForward === 'function') {
    if (history.canGoForward()) history.goForward();
    return;
  }
  if (typeof webContents.canGoForward === 'function' && webContents.canGoForward()) {
    webContents.goForward();
  }
}

function normalizeUrl(url) {
  if (!url || url === 'about:blank') return 'comex://launchpad';
  return url;
}

function normalizeTitle(url, title) {
  if (normalizeUrl(url) === 'comex://launchpad') return 'Comex Launchpad';
  return title;
}

function notifyRenderer(tabId, data) {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  mainWindow.webContents.send('tab-update', tabId, data);
}

function detachView(view) {
  if (!mainWindow || mainWindow.isDestroyed() || !view) return;
  try {
    mainWindow.contentView.removeChildView(view);
  } catch {
    // View was not attached.
  }
}

function syncActiveView() {
  if (!mainWindow || mainWindow.isDestroyed()) return;

  console.log('[SYNC] syncActiveView called. activeTabId:', activeTabId, 'isHidden:', currentBounds.isHidden);
  console.log('[SYNC] currentBounds:', JSON.stringify(currentBounds));

  // First, determine if we should show a view at all
  const shouldShowView = activeTabId && views.has(activeTabId) && !currentBounds.isHidden;

  console.log('[SYNC] shouldShowView:', shouldShowView);

  // CRITICAL FIX: Always detach ALL views first
  // This ensures no WebContentsView is covering the React UI when not needed
  for (const [tabId, view] of views.entries()) {
    try {
      detachView(view);
      if (typeof view.setVisible === 'function') {
        view.setVisible(false);
      }
      console.log('[SYNC] Detached and hid view for tabId:', tabId);
    } catch (e) {
      console.log('[SYNC] Error detaching view:', e.message);
    }
  }

  // If no view should be shown (internal URL or no active tab), we're done
  if (!shouldShowView) {
    resetVisualCursor();
    updateAgentShield();
    console.log('[SYNC] No view to show. All views detached. React UI fully visible.');
    return;
  }

  // Now attach and configure the active view
  const view = views.get(activeTabId);
  const url = view.webContents.getURL();
  console.log('[SYNC] Active view URL:', url);
  console.log('[SYNC] contentView children before add:', mainWindow.contentView.children?.length || 0);

  // Add the view to the content view hierarchy
  mainWindow.contentView.addChildView(view);
  
  console.log('[SYNC] contentView children after add:', mainWindow.contentView.children?.length || 0);

  // Clamp bounds to prevent child view from overflowing window and snapping to (0,0)
  const winBounds = mainWindow.getContentBounds();
  const clampedX = Math.max(0, Math.round(currentBounds.x || 0));

  // Ensure view.setBounds never sets y <= 0 unless explicitly in fullscreen mode
  const isFullScreen = typeof mainWindow.isFullScreen === 'function' && mainWindow.isFullScreen();
  const rawY = Math.round(currentBounds.y || 0);
  const minChromeTop = isFullScreen ? 0 : 70; // Header + Navbar + Bookmarks bar threshold
  const clampedY = isFullScreen ? Math.max(0, rawY) : Math.max(minChromeTop, rawY);

  const maxWidth = Math.max(0, winBounds.width - clampedX);
  const maxHeight = Math.max(0, winBounds.height - clampedY);

  const widthToUse = currentBounds.width > 0 ? currentBounds.width : maxWidth;
  const heightToUse = currentBounds.height > 0 ? currentBounds.height : maxHeight;

  const finalBounds = {
    x: clampedX,
    y: clampedY,
    width: Math.min(Math.max(0, Math.round(widthToUse)), maxWidth),
    height: Math.min(Math.max(0, Math.round(heightToUse)), maxHeight),
  };

  console.log('[SYNC] Setting clamped view bounds:', JSON.stringify(finalBounds));
  view.setBounds(finalBounds);

  // Make the view visible AFTER bounds are set
  if (typeof view.setVisible === 'function') {
    view.setVisible(true);
    console.log('[SYNC] Set view visible');
  }

  // Ensure active view receives focus
  if (view.webContents && typeof view.webContents.focus === 'function') {
    view.webContents.focus();
    console.log('[SYNC] Focused active view');
  }

  updateAgentShield();
  console.log('[SYNC] syncActiveView completed');
}

function attachTabListeners(tabId, view) {
  const { webContents } = view;

  webContents.on('did-start-loading', () => {
    console.log('[NAV] did-start-loading for tabId:', tabId);
    notifyRenderer(tabId, { isLoading: true });
  });

  webContents.on('did-stop-loading', () => {
    const url = normalizeUrl(webContents.getURL());
    console.log('[NAV] did-stop-loading for tabId:', tabId, 'url:', url);
    notifyRenderer(tabId, {
      isLoading: false,
      url,
      title: normalizeTitle(url, webContents.getTitle()),
      ...getNavState(webContents),
    });

    if (!activeTabId && views.has(tabId)) {
      activeTabId = tabId;
    }
    if (tabId === activeTabId && url !== 'comex://launchpad') {
      currentBounds.isHidden = false;
      syncActiveView();
    }
  });

  webContents.on('did-fail-load', (_event, _code, _desc, _url, isMainFrame) => {
    if (!isMainFrame) return;
    console.log('[NAV] did-fail-load for tabId:', tabId);
    notifyRenderer(tabId, { isLoading: false, ...getNavState(webContents) });
  });

  webContents.on('page-title-updated', (_event, title) => {
    const url = normalizeUrl(webContents.getURL());
    console.log('[NAV] page-title-updated for tabId:', tabId, 'title:', title);
    notifyRenderer(tabId, { title: normalizeTitle(url, title) });
  });

  webContents.on('page-favicon-updated', (_event, favicons) => {
    if (favicons && favicons.length > 0) {
      console.log('[NAV] page-favicon-updated for tabId:', tabId);
      notifyRenderer(tabId, { favicon: favicons[0] });
    }
  });

  webContents.on('did-navigate', (_event, url) => {
    const normalized = normalizeUrl(url);
    console.log('[NAV] did-navigate for tabId:', tabId, 'url:', normalized);
    notifyRenderer(tabId, {
      url: normalized,
      title: normalizeTitle(normalized, webContents.getTitle()),
      ...getNavState(webContents),
    });
  });

  webContents.on('did-navigate-in-page', (_event, url) => {
    const normalized = normalizeUrl(url);
    console.log('[NAV] did-navigate-in-page for tabId:', tabId, 'url:', normalized);
    notifyRenderer(tabId, {
      url: normalized,
      ...getNavState(webContents),
    });
  });

  webContents.on('media-started-playing', () => {
    console.log('[NAV] media-started-playing for tabId:', tabId);
    notifyRenderer(tabId, { isAudible: true });
  });

  webContents.on('media-paused', () => {
    console.log('[NAV] media-paused for tabId:', tabId);
    notifyRenderer(tabId, { isAudible: false });
  });

  webContents.setWindowOpenHandler(({ url, disposition }) => {
    console.log('[NAV] window-open-handler triggered for url:', url, 'disposition:', disposition);
    if (url.startsWith('http://') || url.startsWith('https://')) {
      const opener = agentOverlays.get(tabId);
      if (opener && opener.status === 'working' && (disposition === 'foreground-tab' || disposition === 'background-tab')) {
        // A link that wants a new tab (target="_blank"). The agent works in this tab, and a new tab would move your
        // view away from the work while the agent carried on here unseen. Open the link here, as a plain click would.
        console.log('[NAV] Agent tab, opening the link in the same tab:', tabId, url);
        loadTabUrl({ webContents }, url);
        return { action: 'deny' };
      }
      const newTabId = `tab-${Date.now()}`;
      console.log('[NAV] Creating new tab:', newTabId, 'for url:', url);
      if (opener && opener.status === 'working') {
        // The agent's page opened a new tab and the app is about to switch to it: the light follows the work.
        agentOverlays.set(newTabId, { status: 'working', step: opener.step, holdUntil: 0, parent: tabId });
      }
      notifyRenderer('__new_tab__', { newTabId, url });
    }
    return { action: 'deny' };
  });
}

function attachHiddenTabListeners(tabId, view) {
  const { webContents } = view;

  webContents.on('did-fail-load', (_event, _code, _desc, _url, isMainFrame) => {
    if (!isMainFrame) return;
    console.log('[HIDDEN] did-fail-load for tabId:', tabId);
  });

  webContents.on('did-stop-loading', () => {
    console.log('[HIDDEN] did-stop-loading for tabId:', tabId);
  });

  // Explicitly deny window.open so hidden tabs never spawn unexpected popups or trigger __new_tab__ in React
  webContents.setWindowOpenHandler(({ url }) => {
    console.log('[HIDDEN] window-open-handler denied for hidden tabId:', tabId, 'url:', url);
    return { action: 'deny' };
  });

  // No notifyRenderer calls: hidden tabs must never affect visible tab state.
}

function loadTabUrl(view, url) {
  if (!url || url === 'comex://launchpad' || url === 'nexus://launchpad' || url === 'about:blank') {
    view.webContents.loadURL('about:blank').catch(() => {});
    return;
  }
  if (!isSafeNavigationUrl(url)) {
    console.warn('[SECURITY] Blocked navigation to unsafe URL:', url);
    view.webContents.loadURL('about:blank').catch(() => {});
    return;
  }
  view.webContents.loadURL(url).catch(() => {});
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    minWidth: 900,
    minHeight: 600,
    titleBarStyle: 'hiddenInset',
    trafficLightPosition: { x: 16, y: 16 },
    // Benchmark instances open without taking keyboard focus from whatever the user is doing
    ...(process.env.COMEX_BENCH_WINDOW === '1' ? { show: false, focusable: false } : {}),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      allowRunningInsecureContent: false,
    },
  });

  if (process.env.COMEX_BENCH_WINDOW === '1') mainWindow.once('ready-to-show', () => mainWindow.showInactive());

  // The React shell (localhost:5173) should never try to open a new browser window.
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));

  const isDev = process.env.NODE_ENV === 'development' || !app.isPackaged;
  if (isDev) {
    mainWindow.loadURL('http://localhost:5173');
  } else {
    mainWindow.loadFile(path.join(__dirname, '../dist/index.html'));
  }

  if (isVisualCursorEnabled) {
    createCursorWindow();
  }
}

function createCursorWindow() {
  if (!isVisualCursorEnabled || !mainWindow || mainWindow.isDestroyed()) return;
  if (cursorWindow && !cursorWindow.isDestroyed()) return;

  const winBounds = mainWindow.getContentBounds();
  const width = winBounds.width || 1400;
  const height = winBounds.height || 900;
  console.log('[CURSOR] Creating cursorWindow with initial bounds:', { x: winBounds.x, y: winBounds.y, width, height });

  cursorWindow = new BrowserWindow({
    parent: mainWindow,
    width: width,
    height: height,
    x: winBounds.x,
    y: winBounds.y,
    frame: false,
    transparent: true,
    hasShadow: false,
    focusable: false,
    show: true,
    webPreferences: {
      preload: path.join(__dirname, 'cursor_preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });

  cursorWindow.setIgnoreMouseEvents(true, { forward: true });
  cursorWindow.setAlwaysOnTop(true, 'pop-up-menu');
  cursorWindow.loadFile(path.join(__dirname, 'cursor_overlay.html'));
  cursorWindow.showInactive();

  cursorWindow.webContents.on('did-finish-load', () => {
    console.log('[CURSOR] Overlay HTML loaded successfully!');
  });
  cursorWindow.webContents.on('did-fail-load', (_e, code, desc) => {
    console.error('[CURSOR] Overlay HTML failed to load:', code, desc);
  });

  const syncCursorBounds = () => {
    if (!cursorWindow || cursorWindow.isDestroyed() || !mainWindow || mainWindow.isDestroyed()) return;
    cursorWindow.setBounds(mainWindow.getContentBounds());
  };

  mainWindow.on('resize', syncCursorBounds);
  mainWindow.on('move', syncCursorBounds);
  mainWindow.once('ready-to-show', syncCursorBounds);
  mainWindow.on('minimize', () => {
    resetVisualCursor();
  });
  // On focus: cursor remains hidden until the next agent click (no stale restore)
}

app.whenReady().then(() => {
  createWindow();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

function createTabView() {
  const view = new WebContentsView({
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });
  view.webContents.setUserAgent(
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36'
  );
  return view;
}

// Ask Chromium for the exact DevTools target id of a tab, so the agent backend can bind a worker
// to it over CDP without URL-hash tricks.
async function getDevToolsTargetId(webContents) {
  const dbg = webContents.debugger;
  const wasAttached = dbg.isAttached();
  if (!wasAttached) dbg.attach('1.3');
  try {
    const { targetInfo } = await dbg.sendCommand('Target.getTargetInfo');
    return targetInfo.targetId;
  } finally {
    if (!wasAttached) dbg.detach();
  }
}

const AGENT_TAB_ID_PATTERN = /^[a-zA-Z0-9_\-:]{1,100}$/;
const AGENT_TAB_STATUSES = new Set(['working', 'completed', 'failed', 'cancelled', 'blocked']);

// ---------------------------------------------------------------------------------------------
// Agent shield: while an agent works in the tab you are looking at, a transparent native view is
// stacked above that tab. It draws the amber corner lights and a status pill, and because the user's
// mouse and keyboard land on it the page underneath cannot be used. The agent is unaffected: its input
// is sent through the debugging protocol straight to the page, never through this view.
// ---------------------------------------------------------------------------------------------
const agentOverlays = new Map(); // tabId -> { status, step, holdUntil }
let agentShield = null;
let agentShieldReady = false;
let agentShieldAttached = false;

function ensureAgentShield() {
  if (agentShield && !agentShield.webContents.isDestroyed()) return agentShield;
  agentShield = new WebContentsView({
    webPreferences: {
      preload: path.join(__dirname, 'agent_shield_preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  agentShield.setBackgroundColor('#00000000');
  agentShield.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  agentShield.webContents.on('will-navigate', (event) => event.preventDefault());
  agentShieldReady = false;
  agentShieldAttached = false;
  agentShield.webContents
    .loadFile(path.join(__dirname, 'agent_shield.html'))
    .then(() => { agentShieldReady = true; pushAgentShieldState(true); })
    .catch((err) => console.warn('[SHIELD] Could not load shield page:', err.message));
  return agentShield;
}

function pushAgentShieldState(fresh = false) {
  if (!agentShield || !agentShieldReady || agentShield.webContents.isDestroyed()) return;
  const state = agentOverlays.get(activeTabId);
  if (!state) return;
  const payload = JSON.stringify({ status: state.status, step: state.step || '' });
  agentShield.webContents.executeJavaScript(`window.__shield(${payload}, ${fresh ? 'true' : 'false'})`, true)
    .catch(() => { /* shield page is reloading */ });
}

function detachAgentShield() {
  if (agentShield && agentShieldAttached && mainWindow && !mainWindow.isDestroyed()) {
    try { mainWindow.contentView.removeChildView(agentShield); } catch { /* already detached */ }
  }
  agentShieldAttached = false;
}

// Show the shield above the active tab while its agent works (and briefly after, to show the result);
// otherwise remove it. Call after anything that changes the active tab, its bounds or its agent state.
function updateAgentShield() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const state = agentOverlays.get(activeTabId);
  const view = activeTabId ? views.get(activeTabId) : null;
  const viewShown = view && !view.webContents.isDestroyed() && mainWindow.contentView.children.includes(view);
  const active = state && (state.status === 'working' || Date.now() < (state.holdUntil || 0));
  if (!viewShown || !active) {
    detachAgentShield();
    return;
  }
  const shield = ensureAgentShield();
  const wasAttached = agentShieldAttached;
  shield.setBounds(view.getBounds());
  mainWindow.contentView.addChildView(shield); // re-adding keeps it above the tab view
  agentShieldAttached = true;
  pushAgentShieldState(!wasAttached);
  // Keyboard input must not reach the locked page either.
  if (!wasAttached && state.status === 'working' && view.webContents.isFocused()) {
    shield.webContents.focus();
  }
}


// Safety net: other code paths add or move the tab view. While a shield is up, make sure it is still the top
// view and still matches the page it covers; if not, put it back. Cheap: two bounds reads every 400 ms.
setInterval(() => {
  if (!agentShieldAttached || !agentShield || agentShield.webContents.isDestroyed() || !mainWindow || mainWindow.isDestroyed()) return;
  const view = activeTabId ? views.get(activeTabId) : null;
  if (!view || view.webContents.isDestroyed()) return;
  const kids = mainWindow.contentView.children;
  const a = view.getBounds();
  const b = agentShield.getBounds();
  const same = a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height;
  if (kids[kids.length - 1] !== agentShield || !same) updateAgentShield();
}, 400);

ipcMain.on('tabs-create', (event, tabId, url) => {
  if (!isAuthorizedSender(event)) return;
  if (typeof tabId !== 'string' || !tabId) return;
  if (views.has(tabId)) return;

  const view = createTabView();

  views.set(tabId, view);
  attachTabListeners(tabId, view);
  loadTabUrl(view, url);
});

ipcMain.on('tabs-create-hidden-agent', (event, tabId, url) => {
  if (!isAuthorizedSender(event)) return;
  if (typeof tabId !== 'string' || !tabId) return;
  if (hiddenAgentViews.has(tabId) || views.has(tabId)) return;

  const view = createTabView();

  hiddenAgentViews.set(tabId, view);
  attachHiddenTabListeners(tabId, view);
  
  // Append tabId as a hash so agent_service can locate it via CDP
  const targetUrl = url ? `${url}#${tabId}` : `about:blank#${tabId}`;
  loadTabUrl(view, targetUrl);
});

ipcMain.on('tabs-destroy-hidden-agent', (event, tabId) => {
  if (!isAuthorizedSender(event)) return;
  const view = hiddenAgentViews.get(tabId);
  if (!view) return;
  if (!view.webContents.isDestroyed()) view.webContents.close();
  hiddenAgentViews.delete(tabId);
});

// Visible tab opened for a multi-agent worker: shown in the tab bar so the user can watch it.
ipcMain.handle('tabs-open-agent', async (event, { tabId, url, label, groupId } = {}) => {
  if (!isAuthorizedSender(event)) throw new Error('Unauthorized sender');
  if (typeof tabId !== 'string' || !AGENT_TAB_ID_PATTERN.test(tabId)) throw new Error('Invalid agent tab id');
  if (views.has(tabId)) throw new Error(`Tab ${tabId} already exists`);
  const safeLabel = typeof label === 'string' ? label.slice(0, 120) : '';
  // The chat (tab group) this agent works for; the tab joins that group in the tab strip.
  const safeGroup = typeof groupId === 'string' && AGENT_TAB_ID_PATTERN.test(groupId) ? groupId : null;

  const view = createTabView();
  views.set(tabId, view);
  attachTabListeners(tabId, view);
  loadTabUrl(view, url);
  // A worker tab exists to be worked in: it is marked working from the moment it opens. (The chat marks it too, but
  // its "task started" message arrives before this tab exists, so that mark is dropped and cannot be relied on.)
  agentOverlays.set(tabId, { status: 'working', step: safeLabel, holdUntil: 0 });
  notifyRenderer('__agent_tab__', { tabId, url, label: safeLabel, groupId: safeGroup });
  return getDevToolsTargetId(view.webContents);
});

// One tab's debugging target, address and title, so the backend can let a group's agent move to that tab.
ipcMain.handle('tabs-get-info', async (event, tabId) => {
  if (!isAuthorizedSender(event)) throw new Error('Unauthorized sender');
  const view = typeof tabId === 'string' ? views.get(tabId) : null;
  if (!view || view.webContents.isDestroyed()) return null;
  return {
    tabId,
    targetId: await getDevToolsTargetId(view.webContents),
    url: view.webContents.getURL(),
    title: view.webContents.getTitle(),
  };
});

// The agent moved to another tab of its group: ask the interface to show that tab.
ipcMain.on('tabs-request-activate', (event, tabId) => {
  if (!isAuthorizedSender(event)) return;
  if (typeof tabId !== 'string' || !views.has(tabId)) return;
  notifyRenderer('__activate_tab__', { tabId });
});

const cleanStep = (step) => (typeof step === 'string' ? step.replace(/\s+/g, ' ').trim().slice(0, 120) : '');

ipcMain.on('tabs-set-agent-status', (event, tabId, status, step) => {
  if (!isAuthorizedSender(event)) return;
  if (!views.has(tabId)) return;
  // "idle" clears the marker (used a few seconds after a single-agent run ends in the user's own tab)
  if (status === 'idle') {
    agentOverlays.delete(tabId);
    notifyRenderer(tabId, { agentStatus: null, agentStep: '' });
    for (const [childId, child] of agentOverlays) {
      if (child.parent === tabId) { agentOverlays.delete(childId); notifyRenderer(childId, { agentStatus: null, agentStep: '' }); }
    }
    updateAgentShield();
    return;
  }
  if (!AGENT_TAB_STATUSES.has(status)) return;
  const prev = agentOverlays.get(tabId);
  const nextStep = status === 'working' ? (cleanStep(step) || (prev && prev.status === 'working' ? prev.step : '')) : '';
  // A finished agent keeps the shield up for a moment so the result ("Done") is seen, then lets go.
  const holdUntil = status === 'working' ? 0 : Date.now() + 1500;
  agentOverlays.set(tabId, { status, step: nextStep, holdUntil });
  notifyRenderer(tabId, { agentStatus: status, agentStep: nextStep });
  for (const [childId, child] of agentOverlays) {
    if (child.parent === tabId) { agentOverlays.set(childId, { status, step: nextStep, holdUntil, parent: tabId }); notifyRenderer(childId, { agentStatus: status, agentStep: nextStep }); }
  }
  updateAgentShield();
  if (holdUntil) setTimeout(updateAgentShield, 1560);
});

// Which tab the user is looking at, as a debugging target id. The backend asks for this at the start of a run so a
// single agent works in the tab on screen, instead of guessing from the order of Chrome's target list.
ipcMain.handle('tabs-get-active-target', async (event) => {
  if (!isAuthorizedSender(event)) throw new Error('Unauthorized sender');
  const view = activeTabId ? views.get(activeTabId) : null;
  if (!view || view.webContents.isDestroyed()) return null;
  return { tabId: activeTabId, targetId: await getDevToolsTargetId(view.webContents) };
});

// The Stop button on the shield: hand the request to the React shell, which owns stopping agents.
ipcMain.on('agent-shield-stop', (event) => {
  if (!agentShield || agentShield.webContents.isDestroyed() || event.sender !== agentShield.webContents) return;
  notifyRenderer(activeTabId || '', { agentStopRequested: Date.now() });
});

// Live step text for a working agent; ignored unless the tab is currently marked as working, so a late
// progress event can never flip a finished tab back to "working".
ipcMain.on('tabs-set-agent-step', (event, tabId, step) => {
  if (!isAuthorizedSender(event)) return;
  const state = agentOverlays.get(tabId);
  if (!state || state.status !== 'working') return;
  const next = cleanStep(step);
  if (!next || next === state.step) return;
  state.step = next;
  notifyRenderer(tabId, { agentStep: next });
  if (tabId === activeTabId) pushAgentShieldState();
});

ipcMain.on('tabs-destroy', (event, tabId) => {
  if (!isAuthorizedSender(event)) return;
  const view = views.get(tabId);
  if (!view) return;

  detachView(view);
  if (!view.webContents.isDestroyed()) {
    view.webContents.close();
  }
  views.delete(tabId);
  agentOverlays.delete(tabId);

  if (activeTabId === tabId) {
    activeTabId = null;
  }
});

ipcMain.on('tabs-set-active', (event, tabId) => {
  if (!isAuthorizedSender(event)) return;
  activeTabId = tabId;
  syncActiveView();
});

ipcMain.on('tabs-navigate', (event, tabId, url) => {
  if (!isAuthorizedSender(event)) return;
  const view = views.get(tabId);
  if (!view) return;
  loadTabUrl(view, url);
});

ipcMain.on('tabs-go-back', (event, tabId) => {
  if (!isAuthorizedSender(event)) return;
  const view = views.get(tabId);
  if (view) goBack(view.webContents);
});

ipcMain.on('tabs-go-forward', (event, tabId) => {
  if (!isAuthorizedSender(event)) return;
  const view = views.get(tabId);
  if (view) goForward(view.webContents);
});

ipcMain.on('tabs-reload', (event, tabId) => {
  if (!isAuthorizedSender(event)) return;
  const view = views.get(tabId);
  if (!view) return;
  const url = view.webContents.getURL();
  if (!url || url === 'about:blank') return;
  view.webContents.reload();
});

ipcMain.on('tabs-set-bounds', (event, bounds) => {
  if (!isAuthorizedSender(event)) return;
  console.log('[MAIN] tabs-set-bounds received:', bounds);
  currentBounds = bounds || currentBounds;
  syncActiveView();
});

ipcMain.on('cursor-animate', (event, data) => {
  if (!isAuthorizedSender(event)) return;
  console.log(`[CURSOR] Received cursor event x=${data?.x} y=${data?.y} tabId=${data?.tabId}`);
  if (!isVisualCursorEnabled) {
    console.log('[CURSOR] Ignored: isVisualCursorEnabled is false');
    return;
  }
  if (!cursorWindow || cursorWindow.isDestroyed()) {
    console.log('[CURSOR] cursorWindow is null/destroyed, lazily initializing...');
    createCursorWindow();
  }
  if (!cursorWindow || cursorWindow.isDestroyed()) {
    console.error('[CURSOR] Could not create cursorWindow!');
    return;
  }

  // Background-tab filtering: only animate if event is for the active foreground tab
  const isTargetActive = !data?.tabId || data.tabId === 'active_tab' || data.tabId === activeTabId;
  if (!isTargetActive) {
    console.log('[CURSOR] Dropped background tab event:', data.tabId, 'vs active:', activeTabId);
    return;
  }
  // Coordinate translation: currentBounds.x + target_x, currentBounds.y + target_y
  const viewX = Math.round(currentBounds.x || 0);
  const viewY = Math.round(currentBounds.y || 0);
  const targetX = Math.round(viewX + (data?.x || 0));
  const targetY = Math.round(viewY + (data?.y || 0));

  console.log('[CURSOR] Dispatching to cursorWindow at translated:', { x: targetX, y: targetY });
  cursorWindow.webContents.send('cursor-animate', {
    x: targetX,
    y: targetY,
    action: data?.action || 'click',
  });
});

ipcMain.on('cursor-reset', (event) => {
  if (!isAuthorizedSender(event)) return;
  resetVisualCursor();
});

// ============================================================================
// Narrowly Scoped Main-Process Agent Request Proxy
// Attaches internalAppToken strictly within trusted main process code.
// The renderer never receives the reusable internal application credential.
// ============================================================================

ipcMain.handle('agent-run', async (event, payload) => {
  if (!isAuthorizedSender(event)) {
    throw new Error('Unauthorized IPC sender');
  }
  if (!payload || typeof payload !== 'object' || typeof payload.task !== 'string') {
    throw new Error('Invalid request payload schema: task is required.');
  }
  if (!internalAppToken) {
    throw new Error('COMEX_INTERNAL_APP_TOKEN is not configured (fail closed).');
  }

  const cleanPayload = { ...payload };
  delete cleanPayload.contextToken; // Remove any renderer-provided credential field
  delete cleanPayload.workerId;     // Renderer initiates user tasks, never worker impersonation
  delete cleanPayload.workerToken;

  if (!cleanPayload.tabId || cleanPayload.tabId === activeTabId) {
    cleanPayload.tabId = 'active_tab';
  }

  const resp = await fetch('http://127.0.0.1:8000/agent/run', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Comex-Internal-Token': internalAppToken,
    },
    body: JSON.stringify(cleanPayload),
  });
  return await resp.json();
});

ipcMain.handle('agent-stop', async (event, taskId) => {
  if (!isAuthorizedSender(event)) throw new Error('Unauthorized IPC sender');
  if (typeof taskId !== 'string' || !taskId) throw new Error('Invalid taskId');
  if (!internalAppToken) throw new Error('COMEX_INTERNAL_APP_TOKEN is not configured (fail closed).');

  const resp = await fetch('http://127.0.0.1:8000/agent/stop', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Comex-Internal-Token': internalAppToken,
    },
    body: JSON.stringify({ taskId }),
  });
  return await resp.json();
});

const activeAgentStreams = new Map();

ipcMain.handle('agent-stream-start', async (event, { streamId, payload }) => {
  if (!isAuthorizedSender(event)) throw new Error('Unauthorized IPC sender');
  if (typeof streamId !== 'string' || !streamId) throw new Error('Invalid streamId');
  if (!payload || typeof payload !== 'object' || typeof payload.task !== 'string') {
    throw new Error('Invalid request payload schema: task is required.');
  }
  if (!internalAppToken) {
    throw new Error('COMEX_INTERNAL_APP_TOKEN is not configured (fail closed).');
  }

  const cleanPayload = { ...payload };
  delete cleanPayload.contextToken;
  delete cleanPayload.workerId;
  delete cleanPayload.workerToken;

  if (!cleanPayload.tabId || cleanPayload.tabId === activeTabId) {
    cleanPayload.tabId = 'active_tab';
  }

  const controller = new AbortController();
  activeAgentStreams.set(streamId, controller);

  try {
    const resp = await fetch('http://127.0.0.1:8000/agent/run/stream', {
      method: 'POST',
      signal: controller.signal,
      headers: {
        'Content-Type': 'application/json',
        'X-Comex-Internal-Token': internalAppToken,
      },
      body: JSON.stringify(cleanPayload),
    });

    if (!resp.ok) {
      const errText = await resp.text();
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send(`agent-stream-error:${streamId}`, `HTTP ${resp.status}: ${errText}`);
      }
      activeAgentStreams.delete(streamId);
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      const textChunk = decoder.decode(value, { stream: true });
      if (!mainWindow || mainWindow.isDestroyed()) break;
      mainWindow.webContents.send(`agent-stream-chunk:${streamId}`, textChunk);
    }

    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(`agent-stream-end:${streamId}`);
    }
  } catch (err) {
    if (err.name !== 'AbortError' && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(`agent-stream-error:${streamId}`, err.message || String(err));
    }
  } finally {
    activeAgentStreams.delete(streamId);
  }
});

ipcMain.on('agent-stream-abort', (event, streamId) => {
  if (!isAuthorizedSender(event)) return;
  const controller = activeAgentStreams.get(streamId);
  if (controller) {
    controller.abort();
    activeAgentStreams.delete(streamId);
  }
});

