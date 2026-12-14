import React, { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import TabStrip from './components/Chrome/TabStrip';
import Toolbar from './components/Chrome/Toolbar';
import PageArea from './components/Chrome/PageArea';
import { BookmarkBar, ClosedToast, NoticeBar } from './components/Chrome/ChromeBars';
import ShortcutsModal from './components/Modals/ShortcutsModal';
import { classifyIntent } from './agents/IntentClassifier';
import { useBrowser, useUiCommands } from './shell/useBrowser';
import { popupTheme, toNativeRect } from './shell/geometry';
import { toNavigableUrl } from './shell/omnibox';
import './App.css';
import './components/Chrome/Chrome.css';

// The drawer pulls in gsap and the markdown renderer, which the browser chrome does not need: load it on its own,
// the first time it is opened, and keep it mounted after that so a chat survives closing the drawer.
const ChatDrawer = lazy(() => import('./components/Chat/ChatDrawer'));

// Must match ChatDrawer's default width (src/components/Chat/ChatDrawer.jsx). Defined here so reading it does not
// eagerly pull in the drawer's module.
const DRAWER_WIDTH = 440;

const popupBridge = () => window.nexusNative?.browser?.popup;

// The drawer listens for this once it has loaded; until then nothing consumes the event, so knock again for a moment.
// A run therefore starts on the same tick as the prompt, whether the drawer was already open or is still loading.
function dispatchLandingPrompt(detail) {
  const deadline = Date.now() + 10000;
  const send = () => {
    if (detail.handled) return;
    window.dispatchEvent(new CustomEvent('comex-landing-prompt', { detail }));
    if (detail.handled || Date.now() > deadline) return;
    setTimeout(send, 50);
  };
  send();
}

function elapsedText(since) {
  if (!since) return '';
  const s = Math.max(0, Math.round((Date.now() - since) / 1000));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}

const AGENT_TITLES = { working: 'Agent working in this tab', completed: 'Agent finished', failed: 'Agent failed', cancelled: 'Agent stopped', blocked: 'Agent blocked' };

/**
 * The browser window. Tabs and groups belong to the main process (TabManager); this renders its state and sends its
 * commands. Chat state per group, and what the AI is doing in each group, stay here: they are about the chat.
 */
export default function App() {
  const { state, command, isNative } = useBrowser();
  const [isChatOpen, setIsChatOpen] = useState(false);
  const [drawerWidth, setDrawerWidth] = useState(DRAWER_WIDTH);
  const [isShortcutsOpen, setIsShortcutsOpen] = useState(false);
  const [renamingGroupId, setRenamingGroupId] = useState(null);
  const [groupTitles, setGroupTitles] = useState({}); // groupId -> the chat's title, a label for unnamed groups
  // groupId -> { state: working | done | failed | stopped, since }: what the AI is doing in each group. A finished
  // state stays until you have looked at that group, so a background group that finished is noticed.
  const [groupActivity, setGroupActivity] = useState({});
  const omniboxRef = useRef(null);

  const session = state?.session;
  const tabs = session?.tabs || [];
  const activeTab = tabs.find((t) => t.id === session?.activeTabId) || tabs[0] || null;
  const bookmarks = state?.bookmarks || [];

  const toggleChat = useCallback(() => setIsChatOpen((v) => !v), []);

  useUiCommands({
    'focus-omnibox': () => omniboxRef.current?.focus(),
    'toggle-assistant': toggleChat,
    'show-shortcuts': () => setIsShortcutsOpen(true),
    'rename-group': ({ groupId }) => setRenamingGroupId(groupId),
    'agent-stop': () => window.dispatchEvent(new CustomEvent('comex-agent-stop')),
  });

  // Without Electron (the preview) there is no main process to catch shortcuts; the page does it.
  useEffect(() => {
    if (isNative) return undefined;
    const onKey = (e) => {
      if (!(e.metaKey || e.ctrlKey)) return;
      const k = e.key.toLowerCase();
      const run = { t: e.shiftKey ? { type: 'reopen-closed' } : { type: 'new-tab' }, w: { type: 'close-tab' } }[k];
      if (run) { e.preventDefault(); command(run); }
      if (k === 'l') { e.preventDefault(); omniboxRef.current?.focus(); }
      if (k === 'j') { e.preventDefault(); toggleChat(); }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [isNative, command, toggleChat]);

  // A new, empty tab puts the cursor in the address bar
  const lastActive = useRef(null);
  useEffect(() => {
    if (!activeTab || activeTab.id === lastActive.current) return;
    const fresh = lastActive.current !== null && activeTab.url === 'comex://launchpad';
    lastActive.current = activeTab.id;
    if (fresh) omniboxRef.current?.focus();
  }, [activeTab]);

  // A finished group's mark clears a few seconds after you look at it
  const activeGroupId = activeTab?.groupId || null;
  const activeGroupState = activeGroupId ? groupActivity[activeGroupId]?.state : null;
  useEffect(() => {
    if (!activeGroupId || !activeGroupState || activeGroupState === 'working') return undefined;
    const t = setTimeout(() => setGroupActivity((prev) => {
      if (prev[activeGroupId]?.state === 'working') return prev;
      const next = { ...prev };
      delete next[activeGroupId];
      return next;
    }), 6000);
    return () => clearTimeout(t);
  }, [activeGroupId, activeGroupState]);

  // Hover card for agent tabs, drawn above the page by the popup layer
  const showCard = useCallback((tab, rect) => {
    const popup = popupBridge();
    if (!popup) return;
    const lines = [];
    if (tab.agentLabel) lines.push({ text: tab.agentLabel });
    if (tab.agentStatus === 'working') lines.push({ text: tab.agentStep || 'Starting' });
    try { lines.push({ text: new URL(tab.url).hostname.replace(/^www\./, ''), dim: true }); } catch { /* internal page */ }
    const width = 300;
    const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
    popup.show({
      kind: 'card',
      rect: toNativeRect({ left, top: rect.bottom + 6, width, height: 30 + lines.length * 22 }, { padX: 10, padBottom: 12 }),
      card: { status: tab.agentStatus, title: AGENT_TITLES[tab.agentStatus] || 'Agent', time: tab.agentStatus === 'working' ? elapsedText(tab.agentSince) : '', lines },
      theme: popupTheme(),
    });
  }, []);
  const hideCard = useCallback(() => popupBridge()?.hide(), []);

  // Launchpad prompt: the drawer and the run start at once; the intent classifier only pre-navigates, so it runs
  // beside the run and is dropped if it is slow (it has its own timeout).
  const handleLandingPrompt = useCallback((prompt, mode = 'single') => {
    setIsChatOpen(true);
    if (mode === 'multi') {
      dispatchLandingPrompt({ prompt, mode });
      return;
    }
    dispatchLandingPrompt({ prompt, mode, intent: null });
    classifyIntent(prompt)
      .then((result) => {
        if (!result?.target || result.timedOut) return;
        if (result.intent === 'visible_browser_task' && result.confidence >= 0.6) {
          const url = toNavigableUrl(result.target);
          if (url) command({ type: 'navigate', url });
        }
      })
      .catch(() => { /* the run is already under way */ });
  }, [command]);

  const selectTab = useCallback((tabId) => command({ type: 'activate', tabId }), [command]);
  const openLink = useCallback((url, groupId) => {
    if (/^https?:\/\//i.test(url || '')) command({ type: 'new-tab', url, groupId });
  }, [command]);
  const closeTabs = useCallback((ids, focusId) => command({ type: 'close-tabs', tabIds: ids || [], focusId: focusId || null }), [command]);
  const openChat = useCallback(() => setIsChatOpen(true), []);
  const closeChat = useCallback(() => setIsChatOpen(false), []);
  const setGroupTitle = useCallback((groupId, title) => setGroupTitles((prev) => (prev[groupId] === title ? prev : { ...prev, [groupId]: title })), []);
  const setGroupRunActivity = useCallback((groupId, activity) => setGroupActivity((prev) => ({ ...prev, [groupId]: activity })), []);

  // The chat is a separate chunk: the chunk is warmed once the window is idle, and the drawer is then mounted (it
  // renders nothing while closed) so a saved conversation's tab-strip title and history are restored without the
  // user having to open it. Keeping it mounted afterwards lets its state survive closing the drawer.
  const [chatMounted, setChatMounted] = useState(false);
  useEffect(() => {
    if (isChatOpen) setChatMounted(true);
  }, [isChatOpen]);

  useEffect(() => {
    let cancelled = false;
    const load = () => {
      import('./components/Chat/ChatDrawer')
        .then(() => { if (!cancelled) setChatMounted(true); })
        .catch(() => { /* opened later, if at all */ });
    };
    if (typeof requestIdleCallback === 'function') {
      const id = requestIdleCallback(load, { timeout: 3000 });
      return () => { cancelled = true; cancelIdleCallback(id); };
    }
    const id = setTimeout(load, 1500);
    return () => { cancelled = true; clearTimeout(id); };
  }, []);

  // Decorative work on the Launchpad (the dot field) stops while an agent is working; it cannot be paused through
  // PageArea, which owns it, so it listens for this event instead.
  useEffect(() => {
    window.dispatchEvent(new CustomEvent('comex-agent-run', { detail: { running: activeGroupState === 'working' } }));
  }, [activeGroupState]);

  if (!session) return <div className="nexus-app-container" />;

  return (
    <div className="nexus-app-container" style={{ '--drawer-w': `${drawerWidth}px` }}>
      <header className="browser-header">
        <div className="browser-topbar">
          <div className="traffic-spacer" aria-hidden="true" />
          <TabStrip
            session={session}
            groupActivity={groupActivity}
            groupTitles={groupTitles}
            command={command}
            renamingGroupId={renamingGroupId}
            setRenamingGroupId={setRenamingGroupId}
            onShowCard={showCard}
            onHideCard={hideCard}
          />
          <div className="topbar-end">
            <ClosedToast lastClosed={session.lastClosed} command={command} />
          </div>
        </div>
        <Toolbar
          ref={omniboxRef}
          tab={activeTab}
          tabs={tabs}
          bookmarks={bookmarks}
          command={command}
          isChatOpen={isChatOpen}
          onToggleChat={toggleChat}
          unreadCount={0}
        />
        <BookmarkBar bookmarks={bookmarks} command={command} />
        <NoticeBar tab={activeTab} command={command} />
      </header>

      <div className="browser-body-layout">
        <PageArea
          tab={activeTab}
          isChatOpen={isChatOpen}
          covered={isShortcutsOpen}
          command={command}
          onOpenChat={openChat}
          onSubmitLandingPrompt={handleLandingPrompt}
        />
        {chatMounted && (
          <Suspense fallback={null}>
            <ChatDrawer
              isOpen={isChatOpen}
              onClose={closeChat}
              activeTab={activeTab}
              tabs={tabs}
              onSelectTab={selectTab}
              onOpenLink={openLink}
              onCloseTabs={closeTabs}
              onGroupTitle={setGroupTitle}
              onGroupActivity={setGroupRunActivity}
              width={drawerWidth}
              onWidthChange={setDrawerWidth}
            />
          </Suspense>
        )}
      </div>

      <ShortcutsModal isOpen={isShortcutsOpen} onClose={() => setIsShortcutsOpen(false)} />
    </div>
  );
}
