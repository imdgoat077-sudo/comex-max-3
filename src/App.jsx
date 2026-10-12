import React, { useState, useEffect, useRef } from 'react';
import BrowserNavbar from './components/Navbar/BrowserNavbar';
import BookmarksBar from './components/Bookmarks/BookmarksBar';
import BrowserCanvas from './components/Canvas/BrowserCanvas';
import ChatDrawer, { DRAWER_WIDTH } from './components/Chat/ChatDrawer';
import ShortcutsModal from './components/Modals/ShortcutsModal';
import { classifyIntent } from './agents/IntentClassifier';
import './App.css';

const AGENT_SERVICE = 'http://127.0.0.1:8000';
// Every tab belongs to a tab group, and a group has one chat. A tab the user opens is a group of its own; tabs that
// agents open for a chat (and links opened from that chat) join the chat's group. Membership is explicit: it is set
// when a tab is created, never guessed from its address or title.
const ownGroup = (tabId) => `grp-${tabId}`;
const groupOf = (tab) => tab?.groupId || ownGroup(tab?.id);

// A tab joins its group right after the group's last tab, so a group stays together in the strip.
function insertIntoGroup(tabs, newTab) {
  let at = -1;
  tabs.forEach((t, i) => { if (groupOf(t) === newTab.groupId) at = i; });
  if (at < 0) return [...tabs, newTab];
  return [...tabs.slice(0, at + 1), newTab, ...tabs.slice(at + 1)];
}

// Tell the backend a tab closed: it leaves its group; the chat closes only when the group has no tabs left.
const reportTabClosed = (tabId) => {
  fetch(`${AGENT_SERVICE}/chat/tabs/${encodeURIComponent(tabId)}/closed`, { method: 'POST' }).catch(() => {});
};

export default function App() {
  // Master Tab State
  const [tabs, setTabs] = useState([
    {
      id: 'tab-1',
      title: 'Comex Launchpad',
      url: 'comex://launchpad',
      history: ['comex://launchpad'],
      historyIndex: 0,
      isLoading: false,
      isBookmarked: false,
      canGoBack: false,
      canGoForward: false,
      groupId: ownGroup('tab-1'),
    }
  ]);
  const [groupTitles, setGroupTitles] = useState({}); // groupId -> the chat's title, shown on the group chip
  // groupId -> { state: working | done | failed | stopped, since }: what the AI is doing in each group, drawn in the
  // tab strip. A finished state stays until you have looked at that group, so a background group that finished is seen.
  const [groupActivity, setGroupActivity] = useState({});

  const [activeTabId, setActiveTabId] = useState('tab-1');
  const [isChatOpen, setIsChatOpen] = useState(false);
  const [drawerWidth, setDrawerWidth] = useState(DRAWER_WIDTH);
  const [unreadCount, setUnreadCount] = useState(0);
  const [isShortcutsOpen, setIsShortcutsOpen] = useState(false);
  const [landingHistory, setLandingHistory] = useState([]);

  const activeTab = tabs.find(t => t.id === activeTabId) || tabs[0];
  // Agent tabs whose worker is still running; the first one opened is focused so the user can watch it.
  const workingAgentTabsRef = useRef(new Set());

  // Initialize tabs in Electron
  useEffect(() => {
    if (window.nexusNative?.tabs) {
      window.nexusNative.tabs.create('tab-1', 'comex://launchpad');
      window.nexusNative.tabs.setActive('tab-1');

      window.nexusNative.tabs.onUpdate((tabId, data) => {
        // A multi-agent worker opened its own visible tab (Electron already created the view)
        if (tabId === '__agent_tab__' && data.tabId) {
          const shouldFocus = workingAgentTabsRef.current.size === 0;
          workingAgentTabsRef.current.add(data.tabId);
          setTabs(prevTabs => prevTabs.some(t => t.id === data.tabId) ? prevTabs : insertIntoGroup(prevTabs, {
            groupId: data.groupId || ownGroup(data.tabId),
            id: data.tabId,
            title: data.label || data.url,
            url: data.url,
            history: [data.url],
            historyIndex: 0,
            isLoading: true,
            isBookmarked: false,
            canGoBack: false,
            canGoForward: false,
            agentStatus: 'working',
            agentLabel: data.label,
            agentStep: '',
            agentSince: Date.now(),
          }));
          if (shouldFocus) setActiveTabId(data.tabId);
          return;
        }

        // An agent moved to another tab of its group: show that tab
        if (tabId === '__activate_tab__' && data.tabId) {
          setActiveTabId(data.tabId);
          return;
        }

        // "Stop" pressed on the agent shield over the page
        if (data.agentStopRequested) {
          window.dispatchEvent(new CustomEvent('comex-agent-stop'));
          return;
        }

        if (data.agentStatus && data.agentStatus !== 'working') {
          workingAgentTabsRef.current.delete(tabId);
        }

        // Main process signals a new-window request → create a new Comex tab
        if (tabId === '__new_tab__' && data.url) {
          const newTabId = data.newTabId || `tab-${Date.now()}`;
          
          window.nexusNative.tabs.create(newTabId, data.url);
          // Let the useEffect handle sync to main process to avoid race conditions
          // window.nexusNative.tabs.setActive(newTabId);
          
          setTabs(prevTabs => {
            const newTab = {
              id: newTabId,
              title: data.url,
              url: data.url,
              history: [data.url],
              historyIndex: 0,
              isLoading: true,
              isBookmarked: false,
              canGoBack: false,
              canGoForward: false,
              groupId: ownGroup(newTabId),
            };
            return [...prevTabs, newTab];
          });
          
          setActiveTabId(newTabId);
          return;
        }

        setTabs(prevTabs => prevTabs.map(tab => {
          if (tab.id === tabId) {
            return {
              ...tab,
              title: data.title !== undefined ? data.title : tab.title,
              favicon: data.favicon !== undefined ? data.favicon : tab.favicon,
              url: data.url !== undefined ? data.url : tab.url,
              isLoading: data.isLoading !== undefined ? data.isLoading : tab.isLoading,
              canGoBack: data.canGoBack !== undefined ? data.canGoBack : tab.canGoBack,
              canGoForward: data.canGoForward !== undefined ? data.canGoForward : tab.canGoForward,
              agentStatus: data.agentStatus !== undefined ? data.agentStatus : tab.agentStatus,
              agentStep: data.agentStep !== undefined ? data.agentStep : tab.agentStep,
              agentSince: data.agentStatus === 'working' && tab.agentStatus !== 'working' ? Date.now() : tab.agentSince,
            };
          }
          return tab;
        }));
      });
    }
  }, []);

  // Sync active tab to Electron
  useEffect(() => {
    if (window.nexusNative?.tabs) {
      window.nexusNative.tabs.setActive(activeTabId);
    }
  }, [activeTabId]);

  // Dynamic Tab Title, Favicon, URL, Audio status, and Nav state update from Webview / Web page (Fallback for non-electron)
  const handleUpdateTabInfo = (tabId, title, favicon = null, url = null, isAudible = null, navState = null) => {
    if (!title && !favicon && !url && isAudible === null && !navState) return;
    setTabs(prevTabs => prevTabs.map(tab => {
      if (tab.id === tabId) {
        return {
          ...tab,
          title: title || tab.title,
          favicon: favicon || tab.favicon,
          url: url || tab.url,
          isAudible: isAudible !== null ? isAudible : tab.isAudible,
          canGoBack: navState?.canGoBack !== undefined ? navState.canGoBack : tab.canGoBack,
          canGoForward: navState?.canGoForward !== undefined ? navState.canGoForward : tab.canGoForward,
        };
      }
      return tab;
    }));
  };

  // Helper to extract clean page title from URL
  const getTitleFromUrl = (targetUrl) => {
    if (targetUrl === 'comex://launchpad' || targetUrl === 'nexus://launchpad' || !targetUrl) return 'Comex Launchpad';
    try {
      const urlObj = new URL(targetUrl);
      if (urlObj.hostname.includes('google.com')) return `Google Search`;
      if (urlObj.hostname.includes('wikipedia.org')) return `Quantum Teleportation - Wikipedia`;
      if (urlObj.hostname.includes('github.com')) return `comex-browser/core - GitHub`;
      if (urlObj.hostname.includes('ycombinator.com')) return `Hacker News`;
      return urlObj.hostname;
    } catch {
      return targetUrl;
    }
  };

  // Add new tab. Without a group it is a group (and a chat) of its own; with one it joins that group's chat.
  const handleAddTab = (initialUrl = 'comex://launchpad', groupId = null) => {
    const newTabId = `tab-${Date.now()}`;
    if (window.nexusNative?.tabs) {
      window.nexusNative.tabs.create(newTabId, initialUrl);
    }
    const newTab = {
      id: newTabId,
      title: getTitleFromUrl(initialUrl),
      url: initialUrl,
      history: [initialUrl],
      historyIndex: 0,
      isLoading: initialUrl !== 'comex://launchpad',
      isBookmarked: false,
      canGoBack: false,
      canGoForward: false,
      groupId: groupId || ownGroup(newTabId),
    };
    setTabs(prev => (groupId ? insertIntoGroup(prev, newTab) : [...prev, newTab]));
    setActiveTabId(newTabId);
    if (groupId) {
      fetch(`${AGENT_SERVICE}/chat/groups/join`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ group_id: groupId, tab_id: newTabId, role: 'link' }),
      }).catch(() => {});
    }
    return newTabId;
  };

  // A link clicked in the chat opens in a new tab of that chat's group
  const handleOpenLinkInGroup = (url, groupId) => {
    if (!/^https?:\/\//i.test(url || '')) return;
    handleAddTab(url, groupId);
  };

  // After a run: close the agent tabs that are no longer needed, and show the one holding the answer.
  // Side effects run once, outside the state updater (React may call updaters twice).
  const tabsRef = useRef(tabs);
  tabsRef.current = tabs;
  const handleCloseTabs = (ids, focusId = null) => {
    const current = tabsRef.current;
    const closing = new Set((ids || []).filter((id) => id && id !== focusId && current.some((t) => t.id === id)));
    if (current.length - closing.size < 1) return; // never close the last tab
    closing.forEach((id) => {
      workingAgentTabsRef.current.delete(id);
      window.nexusNative?.tabs?.destroy(id);
      reportTabClosed(id);
    });
    if (closing.size) setTabs((prev) => prev.filter((t) => !closing.has(t.id)));
    if (focusId && current.some((t) => t.id === focusId)) setActiveTabId(focusId);
  };

  // A finished group's mark clears a few seconds after you look at it
  const activeGroupId = activeTab ? (activeTab.groupId || ownGroup(activeTab.id)) : null;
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

  // Keep a valid active tab if the active one was closed by handleCloseTabs
  useEffect(() => {
    if (!tabs.some((t) => t.id === activeTabId) && tabs.length) setActiveTabId(tabs[tabs.length - 1].id);
  }, [tabs, activeTabId]);

  // Select active tab
  const handleSelectTab = (id) => {
    setActiveTabId(id);
  };

  // Close tab
  const handleCloseTab = (idToClose) => {
    workingAgentTabsRef.current.delete(idToClose);
    reportTabClosed(idToClose);
    if (tabs.length === 1) {
      // Don't close last tab; reset it to launchpad instead
      const remainingId = tabs[0].id;
      if (window.nexusNative?.tabs) {
        window.nexusNative.tabs.navigate(remainingId, 'comex://launchpad');
      }
      setTabs([{
        id: remainingId,
        title: 'Comex Launchpad',
        url: 'comex://launchpad',
        history: ['comex://launchpad'],
        historyIndex: 0,
        isLoading: false,
        isBookmarked: false,
        canGoBack: false,
        canGoForward: false,
        groupId: ownGroup(`${remainingId}-${Date.now()}`), // a fresh chat for the reset tab
      }]);
      setActiveTabId(remainingId);
      return;
    }

    if (window.nexusNative?.tabs) {
      window.nexusNative.tabs.destroy(idToClose);
    }

    const closedIndex = tabs.findIndex(t => t.id === idToClose);
    const updatedTabs = tabs.filter(t => t.id !== idToClose);
    setTabs(updatedTabs);

    if (activeTabId === idToClose) {
      const nextActiveIndex = Math.max(0, closedIndex - 1);
      setActiveTabId(updatedTabs[nextActiveIndex].id);
    }
  };

  // Navigate within active tab
  const handleNavigate = (target) => {
    if (target === 'BACK' || target === 'FORWARD') {
      if (window.nexusNative?.tabs) {
        target === 'BACK' ? window.nexusNative.tabs.goBack(activeTabId) : window.nexusNative.tabs.goForward(activeTabId);
      } else {
        window.dispatchEvent(new CustomEvent('comex-webview-nav', {
          detail: { action: target, tabId: activeTabId }
        }));
      }
      return;
    }

    if (window.nexusNative?.tabs) {
      window.nexusNative.tabs.navigate(activeTabId, target);
    }

    setTabs(prevTabs => prevTabs.map(tab => {
      if (tab.id !== activeTabId) return tab;

      const truncatedHistory = tab.history.slice(0, tab.historyIndex + 1);
      const newHistory = [...truncatedHistory, target];
      const newIndex = newHistory.length - 1;

      return {
        ...tab,
        url: target,
        title: getTitleFromUrl(target),
        history: newHistory,
        historyIndex: newIndex,
        isLoading: true
      };
    }));

    if (!window.nexusNative?.tabs) {
      // Fallback reset loading state
      setTimeout(() => {
        setTabs(prevTabs => prevTabs.map(tab => {
          if (tab.id === activeTabId) {
            return { ...tab, isLoading: false };
          }
          return tab;
        }));
      }, 450);
    }
  };

  // Reload current page
  const handleReload = () => {
    if (window.nexusNative?.tabs) {
      window.nexusNative.tabs.reload(activeTabId);
    } else {
      window.dispatchEvent(new CustomEvent('comex-webview-nav', {
        detail: { action: 'RELOAD', tabId: activeTabId }
      }));
    }

    setTabs(prev => prev.map(tab => {
      if (tab.id === activeTabId) {
        return { ...tab, isLoading: true };
      }
      return tab;
    }));

    if (!window.nexusNative?.tabs) {
      setTimeout(() => {
        setTabs(prev => prev.map(tab => {
          if (tab.id === activeTabId) {
            return { ...tab, isLoading: false };
          }
          return tab;
        }));
      }, 500);
    }
  };

  // Go Home
  const handleGoHome = () => {
    handleNavigate('comex://launchpad');
  };

  // Toggle AI Chat Drawer
  const handleToggleChat = () => {
    setIsChatOpen(!isChatOpen);
    if (!isChatOpen) {
      setUnreadCount(0);
    }
  };

  // Keyboard Shortcuts Listener
  useEffect(() => {
    const handleKeyDown = (e) => {
      if (e.metaKey || e.ctrlKey) {
        if (e.key === 't' || e.key === 'T') {
          e.preventDefault();
          handleAddTab();
        } else if (e.key === 'w' || e.key === 'W') {
          e.preventDefault();
          handleCloseTab(activeTabId);
        } else if (e.key === 'r' || e.key === 'R') {
          e.preventDefault();
          handleReload();
        } else if (e.key === 'j' || e.key === 'J') {
          e.preventDefault();
          handleToggleChat();
        }
      }
    };

    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [activeTabId, isChatOpen]);


  // Landing AI prompt: route by semantic intent using the LLM classifier.
  // - research -> keep the user on the landing page / sidebar chat flow.
  // - visible_browser_task -> create a visible tab and switch workspaces.
  // Ambiguous requests default safely to research.
  const handleLandingPrompt = async (prompt, mode = 'single') => {
    // Multi-agent runs open their own tabs, so there is no tab intent to classify.
    if (mode === 'multi') {
      setIsChatOpen(true);
      window.dispatchEvent(new CustomEvent('comex-landing-prompt', { detail: { prompt, mode } }));
      return;
    }

    const lowerPrompt = prompt.toLowerCase();
    const isHiddenExamplePoc = lowerPrompt.includes('hidden background tab')
      && lowerPrompt.includes('example.com')
      && lowerPrompt.includes('without showing the browser tab');

    if (isHiddenExamplePoc && window.nexusNative?.tabs?.createHiddenAgentTab) {
      const hiddenTabId = `hidden-agent-${Date.now()}`;
      const timestamp = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

      setLandingHistory((prev) => [{
        id: `landing_${Date.now()}`,
        title: prompt,
        status: 'working',
        result: 'Working in hidden background tab…',
        timestamp,
      }, ...prev].slice(0, 6));

      try {
        window.nexusNative.tabs.createHiddenAgentTab(hiddenTabId, 'https://example.com');

        let data;
        if (window.nexusNative?.agent?.run) {
          data = await window.nexusNative.agent.run({
            task: 'Open https://example.com, read the page title and the main heading, and return both exactly as: Page Title: <title>\\nMain Heading: <heading>. Do not interact with any visible tab.',
            tabId: hiddenTabId,
            url: 'https://example.com',
            taskId: `task_${Date.now()}`,
          });
        } else {
          const response = await fetch('http://127.0.0.1:8000/agent/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              task: 'Open https://example.com, read the page title and the main heading, and return both exactly as: Page Title: <title>\\nMain Heading: <heading>. Do not interact with any visible tab.',
              tabId: hiddenTabId,
              url: 'https://example.com',
              taskId: `task_${Date.now()}`,
            })
          });
          data = await response.json();
        }
        const resultText = data.success ? data.result : data.error || 'Hidden-tab task failed.';

        setLandingHistory((prev) => prev.map((item, index) => index === 0 ? {
          ...item,
          status: data.success ? 'completed' : 'failed',
          result: resultText,
        } : item));
      } catch (error) {
        setLandingHistory((prev) => prev.map((item, index) => index === 0 ? {
          ...item,
          status: 'failed',
          result: error.message || 'Hidden-tab task failed.',
        } : item));
      }

      return;
    }

    try {
      const result = await classifyIntent(prompt);
      const { intent, confidence, target } = result || {};

      if (intent === 'visible_browser_task' && confidence >= 0.6) {
        const newTabId = `tab-${Date.now()}`;
        const nextUrl = target || 'comex://launchpad';

        // Pre-emptively adjust bounds for chat drawer before tab activation
        if (window.nexusNative?.tabs?.setBounds) {
          const chatWidth = Math.min(drawerWidth, Math.round(window.innerWidth * 0.92));
          window.nexusNative.tabs.setBounds({
            x: 0,
            y: 138,
            width: Math.max(0, window.innerWidth - chatWidth),
            height: Math.max(0, window.innerHeight - 138),
            isHidden: false
          });
        }

        if (window.nexusNative?.tabs) {
          window.nexusNative.tabs.create(newTabId, nextUrl);
          window.nexusNative.tabs.setActive(newTabId);
        }

        const newTab = {
          id: newTabId,
          title: getTitleFromUrl(nextUrl),
          url: nextUrl,
          history: [nextUrl],
          historyIndex: 0,
          isLoading: true,
          isBookmarked: false,
          canGoBack: false,
          canGoForward: false,
          groupId: ownGroup(newTabId),
        };

        setTabs((prev) => [...prev, newTab]);
        setActiveTabId(newTabId);
        setIsChatOpen(true);

        requestAnimationFrame(() => {
          window.dispatchEvent(new CustomEvent('comex-landing-prompt', {
            detail: { prompt, visibleTabId: newTabId, intent, mode }
          }));
        });
        return;
      }

      setIsChatOpen(true);
      window.dispatchEvent(new CustomEvent('comex-landing-prompt', { detail: { prompt, intent, mode } }));
    } catch (err) {
      console.error('Intent classification failed:', err);
      setIsChatOpen(true);
      window.dispatchEvent(new CustomEvent('comex-landing-prompt', { detail: { prompt, mode } }));
    }
  };

  return (
    <div className="nexus-app-container" style={{ '--drawer-w': `${drawerWidth}px` }}>
      {/* Master Header Bar */}
      <BrowserNavbar
        tabs={tabs}
        activeTabId={activeTabId}
        groupTitles={groupTitles}
        groupActivity={groupActivity}
        onSelectTab={handleSelectTab}
        onAddTab={() => handleAddTab('comex://launchpad')}
        onCloseTab={handleCloseTab}
        onNavigate={handleNavigate}
        onReload={handleReload}
        onGoHome={handleGoHome}
        onToggleChat={handleToggleChat}
        isChatOpen={isChatOpen}
        unreadCount={unreadCount}
        onOpenShortcuts={() => setIsShortcutsOpen(true)}
      />

      {/* Bookmarks Bar */}
      <BookmarksBar onNavigate={handleNavigate} />

      {/* Main Workspace Frame */}
      <div className="browser-body-layout">
        <BrowserCanvas
          tabs={tabs}
          activeTabId={activeTabId}
          activeTab={activeTab}
          onNavigate={handleNavigate}
          onOpenChat={() => setIsChatOpen(true)}
          onSubmitLandingPrompt={handleLandingPrompt}
          onUpdateTabInfo={handleUpdateTabInfo}
          history={landingHistory}
          isChatOpen={isChatOpen}
        />

        {/* AI Co-Pilot Chat Drawer */}
        <ChatDrawer
          isOpen={isChatOpen}
          onClose={() => setIsChatOpen(false)}
          activeTab={activeTab}
          tabs={tabs}
          onSelectTab={handleSelectTab}
          onOpenLink={handleOpenLinkInGroup}
          onCloseTabs={handleCloseTabs}
          onGroupTitle={(groupId, title) => setGroupTitles((prev) => (prev[groupId] === title ? prev : { ...prev, [groupId]: title }))}
          onGroupActivity={(groupId, activity) => setGroupActivity((prev) => ({ ...prev, [groupId]: activity }))}
          width={drawerWidth}
          onWidthChange={setDrawerWidth}
        />
      </div>

      {/* Shortcuts Modal */}
      <ShortcutsModal
        isOpen={isShortcutsOpen}
        onClose={() => setIsShortcutsOpen(false)}
      />
    </div>
  );
}
