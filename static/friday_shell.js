/* The desktop shell: one quiet top bar and one sidebar (docs/design: the
 * UI redesign spec, slices 2.1, 2.3 and 2.4).
 *
 * The bar holds six things: the lockup (drawn by index.html), who is
 * answering, Laya, "N need you" (index.html's StandaloneApprovals, shown only
 * when something waits), Search and Settings. Lights that must never hide
 * (camera, computer control and its Stop) stay in index.html beside them.
 * Everything else that used to sit in the bar lives in the status flyout
 * behind the "who is answering" chip, in Settings or in Ctrl K.
 *
 * The sidebar replaces the dock and the workspace switcher: Today, Activity,
 * six pinned workspaces, all workspaces, recent chats and Settings.
 *
 * Rules every piece here keeps (tests/unit/test_redesign_shell.py):
 *  - a failure is never drawn as zero or as "all clear": it says what could
 *    not be read and what to do;
 *  - held work is listed by name, never only as a count in a tooltip;
 *  - nothing here approves, grants or spends: the only door to an approval
 *    is the "need you" tray, which this file only asks to open.
 */
(function () {
  'use strict';
  const h = React.createElement;
  const { useState, useEffect, useRef, useCallback } = React;

  // Flyouts render on the body: the bar's backdrop-filter would otherwise be
  // their containing block and pin them inside it.
  const portal = el => ReactDOM.createPortal(el, document.body);
  const api = (url, opts) => (window.apiFetch || window.fetch.bind(window))(url, opts);
  const fname = () => (window.fridayName ? window.fridayName() : 'Friday');

  // Poll a JSON endpoint while the page is visible. {data, error, at}; on a
  // failed read the last good data is kept and `error` says why.
  function usePoll(url, ms, enabled) {
    const [state, setState] = useState({ data: null, error: '', at: 0 });
    useEffect(() => {
      if (!url || enabled === false) return undefined;
      let stopped = false;
      const load = () => {
        if (document.hidden || stopped) return;
        api(url, { cache: 'no-store' }).then(async r => {
          if (!r.ok) throw new Error(r.status === 401 || r.status === 403 ? 'not available on this page' : 'HTTP ' + r.status);
          return r.json();
        }).then(d => { if (!stopped) setState({ data: d, error: '', at: Date.now() }); })
          .catch(e => { if (!stopped) setState(s => ({ data: s.data, error: e.message || 'could not be read', at: s.at })); });
      };
      load();
      const t = setInterval(load, ms);
      document.addEventListener('visibilitychange', load);
      return () => { stopped = true; clearInterval(t); document.removeEventListener('visibilitychange', load); };
    }, [url, ms, enabled]);
    return state;
  }

  // Close a popover on Escape or a press outside it (and outside its trigger).
  function useDismiss(open, setOpen, refs) {
    useEffect(() => {
      if (!open) return undefined;
      const key = e => { if (e.key === 'Escape') { e.stopPropagation(); setOpen(false); } };
      const press = e => { if (!refs.some(r => r.current && r.current.contains(e.target))) setOpen(false); };
      window.addEventListener('keydown', key, true);
      document.addEventListener('pointerdown', press, true);
      return () => { window.removeEventListener('keydown', key, true); document.removeEventListener('pointerdown', press, true); };
    }, [open]);
  }

  // ── Who is answering ────────────────────────────────────────────────────
  // /api/intelligence: serving.model names the seat; its models[] row says
  // whether it runs on this PC. Pure, so the label rule has its own test.
  function answering(intel) {
    const d = intel || {};
    const serving = d.serving || {};
    const id = serving.model;
    if (!id) return { label: 'No model answering', where: '', state: 'none' };
    const row = (Array.isArray(d.models) ? d.models : []).find(m => m && m.id === id);
    // A seat the catalogue does not list: named by its id, where it runs left unsaid.
    if (!row) return { label: String(id), where: '', state: 'unknown' };
    const local = row.local === true || row.state === 'resident' || row.state === 'cold';
    const label = String(row.label || id).replace(/\s*\(.*?\)\s*$/, '');
    return { label, where: local ? 'on this PC' : 'in the cloud', state: local ? 'local' : 'cloud' };
  }

  function readCards() {
    try { return (JSON.parse(localStorage.getItem('friday_holographic_workspace_v1') || '{}') || {}).cards || ''; } catch (_) { return ''; }
  }

  function WhoChip(p) {
    const intel = usePoll('/api/intelligence', 20000);
    const [open, setOpen] = useState(false);
    const chip = useRef(null), panel = useRef(null);
    useDismiss(open, setOpen, [chip, panel]);
    const a = answering(intel.data);
    const down = p.connHealth === 'down';
    const unread = !intel.data && intel.error;
    // Stalled: the status read worked before and fails now. Keep the last known seat on
    // screen, but say it is not current (the retired model pill's 'stalled' state).
    const stalled = !!(intel.data && intel.error);
    const text = down ? fname() + ' is not reachable' : unread ? 'Answering: unknown'
      : a.label + (a.where ? ' · ' + a.where : '') + (stalled ? ' · stalled' : '');
    const state = down ? 'down' : unread ? 'unknown' : stalled ? 'stalled' : a.state;
    const run = fn => () => { setOpen(false); if (fn) fn(); };
    // Home beside the avatar (the stage's own setCards; its floating button is
    // hidden while this shell is up, so the choice has one home: here).
    const holo = window.FridayHolographicWorkspace;
    const homeCards = holo && typeof holo.setCards === 'function' && document.body.dataset.fridayDisplayStyle !== 'classic'
      ? (readCards() || 'shown') : '';
    const toggleHome = () => { const r = holo.setCards(homeCards === 'hidden' ? 'shown' : 'hidden', true); if (r && r.applied === false && window.fridayToast) window.fridayToast('Home stays beside the avatar in this layout.'); };
    return h(React.Fragment, null,
      h('button', {
        ref: chip, type: 'button', className: 'fs-chip fs-who', 'data-state': state, 'data-testid': 'shell-who',
        'aria-expanded': open, 'aria-haspopup': 'dialog', onClick: () => setOpen(o => !o),
        title: down ? 'The page cannot reach ' + fname() + "'s server. Check that " + fname() + ' is running.' : unread ? 'Who is answering could not be read (' + intel.error + ').' : stalled ? fname() + "'s model status is not answering (" + intel.error + '); the last known seat was ' + a.label + '.' : 'Answering you now: ' + text + '. Click for status and quick controls.'
      }, h('span', { className: 'fs-dot', 'aria-hidden': 'true' }), h('span', { className: 'fs-chip-text' }, text), h('span', { className: 'fs-caret', 'aria-hidden': 'true' }, '▾')),
      open && portal(h('div', { ref: panel, className: 'fs-flyout', role: 'dialog', 'aria-label': 'Status and quick controls', 'data-testid': 'shell-flyout' },
        h('section', { className: 'fs-fly-row' },
          h('div', { className: 'fs-fly-copy' }, h('b', null, 'Answering'),
            h('span', null, unread ? 'Could not be read (' + intel.error + '). Open Models to check.' : a.state === 'none' ? 'No model is seated. Open Models to choose one.' : a.label + ', ' + a.where)),
          h('button', { type: 'button', className: 'fs-btn', onClick: run(() => p.onOpenSettings && p.onOpenSettings('intelligence')) }, 'Change')),
        p.machine && h('section', { className: 'fs-fly-row fs-fly-machine' }, h('div', { className: 'fs-fly-copy' }, h('b', null, 'This machine')), p.machine),
        h('section', { className: 'fs-fly-group' },
          h('div', { className: 'fs-fly-label' }, 'Look'),
          p.styleControl ? h('div', { className: 'fs-fly-style' }, p.styleControl) : null,
          h('div', { className: 'fs-fly-actions' },
            p.onOpenScene && h('button', { type: 'button', className: 'fs-btn', onClick: run(p.onOpenScene) }, 'Scene and avatar'),
            window.FridayHolographicWorkspace && h('button', { type: 'button', className: 'fs-btn', onClick: run(() => window.FridayHolographicWorkspace.open()) }, 'Depth'),
            homeCards && h('button', { type: 'button', className: 'fs-btn', 'aria-pressed': homeCards === 'hidden', onClick: run(toggleHome), title: 'Home beside the avatar, or the avatar and the chat on their own' }, homeCards === 'hidden' ? 'Show Home' : 'Hide Home'),
            p.onFullscreen && h('button', { type: 'button', className: 'fs-btn', 'aria-pressed': !!p.fullscreen, onClick: run(p.onFullscreen) }, p.fullscreen ? 'Leave fullscreen' : 'Fullscreen'))),
        h('section', { className: 'fs-fly-group' },
          h('div', { className: 'fs-fly-label' }, 'Quick'),
          h('div', { className: 'fs-fly-actions' },
            p.onQuickDraft && h('button', { type: 'button', className: 'fs-btn', onClick: run(p.onQuickDraft) }, 'Quick draft'),
            p.onCamera && h('button', { type: 'button', className: 'fs-btn', 'aria-pressed': !!p.cameraOn, onClick: run(p.onCamera) }, p.cameraOn ? 'Camera on' : 'Camera'),
            p.onChat && h('button', { type: 'button', className: 'fs-btn', onClick: run(p.onChat) }, p.chatOpen ? 'Close chat' : 'Chat'))),
        h('footer', { className: 'fs-fly-foot' },
          h('button', { type: 'button', className: 'fs-link', onClick: run(() => p.onOpenSettings && p.onOpenSettings()) }, 'All settings'),
          h('a', { className: 'fs-link', href: '/doctor', target: '_blank', rel: 'noopener' }, 'Doctor')))));
  }

  // ── Offline and held work ───────────────────────────────────────────────
  // A held item's name: the queue stores a kind and a payload, no label.
  function heldName(item) {
    const pl = item && item.payload && typeof item.payload === 'object' ? item.payload : {};
    const named = [pl.title, pl.label, pl.name, pl.subject, pl.what].find(v => typeof v === 'string' && v.trim());
    if (named) return named.trim().slice(0, 80);
    const k = String(item && item.kind || 'Held task').replace(/[_.-]+/g, ' ').trim();
    return k.charAt(0).toUpperCase() + k.slice(1);
  }

  function OfflineChip(p) {
    const net = p.net || {};
    const [open, setOpen] = useState(false);
    const [queue, setQueue] = useState({ items: null, error: '' });
    const [busy, setBusy] = useState('');
    const chip = useRef(null), panel = useRef(null);
    useDismiss(open, setOpen, [chip, panel]);
    const paused = Array.isArray(net.paused) ? net.paused : [];
    const offline = net.status === 'offline', degraded = net.status === 'degraded';
    const queued = Number(net.queued) || 0;
    const load = useCallback(() => {
      api('/api/system/offline-queue', { cache: 'no-store' }).then(r => r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))
        .then(d => setQueue({ items: Array.isArray(d.items) ? d.items : [], error: '' }))
        .catch(e => setQueue(q => ({ items: q.items, error: e.message || 'could not be read' })));
    }, []);
    useEffect(() => { if (open) load(); }, [open, queued]);
    if (!offline && !degraded && !queued && !paused.length) return null;
    const held = queued + paused.length;
    const label = (offline ? 'Offline · on this PC' : degraded ? 'Slow connection' : 'Held') + (held ? ' · ' + held + ' held' : '');
    const cancel = id => {
      setBusy(id);
      api('/api/system/offline-queue?id=' + encodeURIComponent(id), { method: 'DELETE' })
        .then(r => r.json()).then(d => {
          if (d.status !== 'ok' && d.status !== 'not_found') throw new Error('The item could not be cancelled.');
          setQueue(q => ({ items: (q.items || []).filter(x => x.id !== id), error: '' }));
          if (window.fridayToast) window.fridayToast(d.status === 'ok' ? 'Cancelled. It will not run.' : 'Already gone: it ran or was cancelled.');
        }).catch(e => { if (window.fridayToast) window.fridayToast(e.message, { error: true }); })
        .finally(() => setBusy(''));
    };
    return h(React.Fragment, null,
      h('button', {
        ref: chip, type: 'button', className: 'fs-chip fs-offline', 'data-state': offline ? 'offline' : degraded ? 'degraded' : 'held',
        'data-testid': 'shell-offline', 'data-friday-connection-state': net.status || 'online', 'aria-expanded': open, onClick: () => setOpen(o => !o),
        title: offline ? (net.ollama_available ? 'Offline. ' + fname() + ' answers from this PC; work that needs the internet waits and resumes by itself.' : 'Offline, and no local model is available.') : degraded ? 'The connection is slow or failing; some work waits.' : 'Some work is waiting.'
      }, h('span', { className: 'fs-dot', 'aria-hidden': 'true' }), h('span', { className: 'fs-chip-text' }, label)),
      open && portal(h('div', { ref: panel, className: 'fs-flyout fs-held', role: 'dialog', 'aria-label': 'Held until you are online', 'data-testid': 'shell-held' },
        h('div', { className: 'fs-fly-label' }, 'Held until you are online · ' + held),
        h('p', { className: 'fs-note' }, 'These resume by themselves when the connection is back.'),
        h('ul', { className: 'fs-held-list' },
          paused.map((x, i) => h('li', { key: 'p' + i }, h('span', { className: 'fs-held-name' }, x.what || x.service || 'Paused work'), h('span', { className: 'fs-held-meta' }, 'resumes by itself'))),
          (queue.items || []).map(x => h('li', { key: x.id }, h('span', { className: 'fs-held-name' }, heldName(x)),
            h('button', { type: 'button', className: 'fs-btn fs-btn-quiet', disabled: busy === x.id, onClick: () => cancel(x.id), 'aria-label': 'Cancel ' + heldName(x) }, busy === x.id ? 'Cancelling…' : 'Cancel')))),
        queue.items === null && queued > 0 && !queue.error && h('p', { className: 'fs-note', role: 'status' }, 'Reading the held list…'),
        queue.error && h('p', { className: 'fs-error', role: 'alert' }, 'The held list could not be read (' + queue.error + '). ' + queued + ' item' + (queued === 1 ? ' is' : 's are') + ' still held; try again in a moment.'),
        !held && h('p', { className: 'fs-note' }, 'Nothing is held. Work that needs the internet waits here, by name.'))));
  }

  // ── Laya ────────────────────────────────────────────────────────────────
  // Her mode in the owner's words (spec decision 7): Off / Watching / Acting.
  // "Suggesting" has no state behind it yet, so it is never shown.
  function layaMode(status) {
    const r = status && status.routing || {};
    if (r.spoken === 'laya' || r.typed === 'laya' || r.tool_head === 'on') return 'acting';
    if (r.typed === 'shadow' || r.tool_head === 'shadow') return 'watching';
    return 'off';
  }

  function LayaChip(p) {
    const st = usePoll('/api/laya/settings/status', 60000);
    const mode = st.data ? layaMode(st.data) : 'unknown';
    const turns = st.data && st.data.turns || {};
    const handled = Number(turns.handled) || 0;
    const title = st.data ? (st.data.routing && st.data.routing.summary || '') + (handled ? ' She handled ' + handled + ' turns since her counts began.' : '') + ' Click for her settings and her off switch.'
      : st.error ? "Laya's status could not be read (" + st.error + '). Open Settings > Laya.' : "Reading Laya's status…";
    return h('button', {
      type: 'button', className: 'fs-chip fs-laya', 'data-mode': mode, 'data-testid': 'shell-laya', title,
      onClick: () => p.onOpenSettings && p.onOpenSettings('laya')
    }, h('span', { className: 'fs-dot', 'aria-hidden': 'true' }), h('span', { className: 'fs-chip-text' }, 'Laya · ' + (mode === 'unknown' ? (st.error ? 'unknown' : '…') : mode)));
  }

  function SearchButton(p) {
    return h('button', { type: 'button', className: 'fs-chip fs-ghost fs-search', 'data-testid': 'shell-search', onClick: p.onOpen, title: 'Search workspaces, settings and actions (Ctrl K)' },
      h('span', { className: 'fs-chip-text' }, 'Search'), h('kbd', null, 'Ctrl K'));
  }

  // ── Sidebar ─────────────────────────────────────────────────────────────
  const PINNED = ['messages', 'calendar', 'news', 'code', 'media', 'library'];
  const PIN_MAX = 10;

  // One live fact per pinned workspace, read from what the workspace itself
  // reads. A fact that cannot be read is left out, never guessed.
  function useFacts(ids) {
    const cal = usePoll(ids.includes('calendar') ? '/api/calendar/today' : null, 120000);
    const facts = {};
    const ev = cal.data && Array.isArray(cal.data.events) ? cal.data.events : null;
    if (ev) {
      const now = Date.now();
      const next = ev.map(e => ({ e, t: Date.parse(e.start || e.start_time || '') })).filter(x => x.t > now).sort((a, b) => a.t - b.t)[0];
      facts.calendar = next ? new Date(next.t).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : 'clear';
    }
    return facts;
  }

  function Sidebar(p) {
    const all = Array.isArray(p.workspaces) ? p.workspaces : [];
    // Pinned: the owner's arranged dock when there is one (p.pinned, hidden ones already
    // left out), else the six defaults. Ten at most; "All workspaces" holds the rest.
    const ids = Array.isArray(p.pinned) ? p.pinned : PINNED;
    const pinned = ids.map(id => all.find(w => w.id === id)).filter(Boolean).slice(0, PIN_MAX);
    const facts = useFacts(pinned.map(w => w.id));
    const recent = (Array.isArray(p.conversations) ? p.conversations : [])
      .filter(c => c && c.status !== 'archived').slice()
      .sort((a, b) => Number(b.last_active_at || 0) - Number(a.last_active_at || 0)).slice(0, 5);
    const item = (key, label, onClick, opts) => h('button', Object.assign({
      type: 'button', key, className: 'fs-nav-item', onClick, 'aria-current': p.current === key ? 'page' : undefined
    }, opts && opts.attrs), opts && opts.glyph && h('span', { className: 'fs-nav-glyph', 'aria-hidden': 'true' }, opts.glyph),
      h('span', { className: 'fs-nav-label' }, label), opts && opts.fact && h('small', { className: 'fs-nav-fact' }, opts.fact));
    return h('nav', { className: 'fs-sidebar', 'aria-label': 'Desktop', 'data-testid': 'shell-sidebar' },
      h('div', { className: 'fs-side-top' },
        item('new-chat', 'New chat', p.onNewChat, { glyph: '+', attrs: { className: 'fs-nav-item fs-nav-new' } }),
        item('today', 'Today', p.onToday, { glyph: '⌂' }),
        item('activity', 'Activity', p.onActivity, { glyph: '◷' })),
      h('div', { className: 'fs-side-label' }, 'Workspaces'),
      pinned.map(w => {
        const isOpen = !!(p.openIds && p.openIds.has && p.openIds.has(w.id));
        return item('ws:' + w.id, w.label, () => p.onOpenWorkspace(w.id), {
          fact: facts[w.id], glyph: (w.label || '?').charAt(0),
          // Open is said, not only drawn: a screen reader hears "News, open".
          attrs: { 'data-workspace': w.id, 'data-open': isOpen ? 'true' : undefined,
            'aria-label': isOpen ? w.label + (facts[w.id] ? ' ' + facts[w.id] : '') + ', open' : undefined }
        });
      }),
      item('all-workspaces', 'All workspaces ›', p.onAllWorkspaces, { glyph: '⋯', attrs: { className: 'fs-nav-item fs-nav-quiet' } }),
      recent.length > 0 && h('div', { className: 'fs-side-label' }, 'Recent'),
      recent.map(c => item('chat:' + c.id, c.title || 'Untitled chat', () => p.onOpenConversation(c.id), { glyph: '·', attrs: { className: 'fs-nav-item fs-nav-chat', title: c.title || 'Untitled chat' } })),
      h('div', { className: 'fs-side-foot' }, item('settings', 'Settings', p.onOpenSettings, { glyph: '⚙' })));
  }

  // "Only you" (spec 1.4): a switch that only the owner's own click on this screen can turn
  // up; no model and no other person can. The keys are services/guarded_settings.GUARDED
  // plus its ROOM_KEY; tests/unit/test_redesign_shell.py fails if one goes unmarked.
  const KEY_PATH = 'M7 14a5 5 0 1 1 4.9-6H22v4h-2v3h-3v-3h-5.1A5 5 0 0 1 7 14zm0-3a2 2 0 1 0 0-4 2 2 0 0 0 0 4z';
  function OnlyYou({ setting }) {
    return h('span', { className: 'fs-only-you', 'data-only-you': setting,
      title: 'Only your own click here can turn this up. No model and no other person can.' },
      h('svg', { viewBox: '0 0 24 24', width: 11, height: 11, 'aria-hidden': 'true' }, h('path', { d: KEY_PATH, fill: 'currentColor', transform: 'translate(0 3)' })),
      'Only you');
  }

  window.FridayShell = { WhoChip, OfflineChip, LayaChip, SearchButton, Sidebar, PINNED, OnlyYou, _answering: answering, _heldName: heldName, _layaMode: layaMode };
})();
