/* Whose Move: Home's Today view (UI redesign 5.2; Stephen chose it to
 * replace the Day view, 2026-12-09). Three columns by who has the next move:
 *
 *   Your move     what waits on you: approval cards (the page's one approval
 *                 feed) and choices (/api/lanes/needs-you). An item opens the
 *                 "Needs you" tray or its workspace; Home never decides a card.
 *   Friday's move what she is working on (/api/lanes/activity), and what is
 *                 held until the PC is online, by name (/api/system/*).
 *   Done today    receipts since midnight (/api/ledger): what, who, where.
 *
 * Rules (tests/unit/test_redesign_shell.py): a column that cannot be read says
 * so with the next step, never "nothing" or zero; held work is named; each
 * empty column says what would appear there.
 */
(function () {
  'use strict';
  const h = React.createElement;
  const { useState, useEffect } = React;
  const SHOWN = 4;

  function usePoll(api, url, ms, active) {
    const [s, set] = useState({ data: null, error: '' });
    useEffect(() => {
      if (!url || !active) return undefined;
      let stopped = false;
      const load = () => {
        if (document.hidden || stopped) return;
        api(url, { cache: 'no-store' }).then(r => {
          if (!r.ok) throw new Error(r.status === 401 || r.status === 403 ? 'this page may not read it' : 'the server answered ' + r.status);
          return r.json();
        }).then(d => { if (!stopped) set({ data: d, error: '' }); })
          .catch(e => { if (!stopped) set(x => ({ data: x.data, error: e.message || 'it could not be reached' })); });
      };
      load();
      const t = setInterval(load, ms);
      window.addEventListener('focus', load);
      window.addEventListener('friday:home-refresh', load);
      return () => { stopped = true; clearInterval(t); window.removeEventListener('focus', load); window.removeEventListener('friday:home-refresh', load); };
    }, [url, ms, active]);
    return s;
  }

  const WORDS = ['No', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine', 'Ten'];
  // The heading: what is yours when something is, a greeting when nothing is.
  function heading(yours, hour) {
    if (yours === 1) return 'One move is yours.';
    if (yours > 1) return (WORDS[yours] || String(yours)) + ' moves are yours.';
    return hour < 5 ? 'A quiet night.' : hour < 12 ? 'Good morning.' : hour < 17 ? 'Good afternoon.' : 'Good evening.';
  }
  function partOfDay(hour) { return hour < 5 ? 'night' : hour < 12 ? 'morning' : hour < 17 ? 'afternoon' : 'evening'; }

  function clock(sec) {
    const n = Number(sec);
    if (!n) return '';
    return new Date(n * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  }
  function who(principal, agent) {
    const p = String(principal || '').toLowerCase();
    if (!p) return '';
    if (p === 'owner' || p.startsWith('owner:') || p === 'you') return 'You';
    if (p === 'laya' || p.startsWith('laya')) return 'Laya';
    if (p === 'friday' || p.startsWith('agent') || p.startsWith('friday')) return agent;
    if (p.startsWith('device:')) return 'Your paired device';
    return principal;
  }
  // Where a receipt's work ran, only when the provider says so; an unknown
  // provider is left unsaid rather than guessed.
  const LOCAL = ['local', 'ollama', 'llama', 'llama.cpp', 'llamacpp', 'lmstudio', 'llama-server'];
  const CLOUD = ['anthropic', 'claude', 'openai', 'google', 'gemini', 'openrouter', 'xai', 'grok', 'mistral', 'groq', 'deepseek', 'together', 'fireworks', 'perplexity', 'cohere'];
  function where(provider) {
    const p = String(provider || '').toLowerCase();
    if (!p) return '';
    if (LOCAL.includes(p) || p.startsWith('local')) return 'on this PC';
    return CLOUD.includes(p) ? 'in the cloud' : '';
  }
  function heldName(item) {
    const pl = item && item.payload && typeof item.payload === 'object' ? item.payload : {};
    const named = [pl.title, pl.label, pl.name, pl.subject, pl.what].find(v => typeof v === 'string' && v.trim());
    if (named) return named.trim().slice(0, 80);
    const k = String(item && item.kind || 'Held task').replace(/[_.-]+/g, ' ').trim();
    return k.charAt(0).toUpperCase() + k.slice(1);
  }

  function Item(p) {
    const body = h(React.Fragment, null,
      h('span', { className: 'wm-item-title' }, p.title),
      p.meta && h('span', { className: 'wm-item-meta' }, p.meta));
    return p.onClick
      ? h('button', { type: 'button', className: 'wm-item', 'data-tone': p.tone, onClick: p.onClick, title: p.hint }, body)
      : h('div', { className: 'wm-item', 'data-tone': p.tone }, body);
  }

  function Column(p) {
    const items = p.items || [];
    const extra = items.length - SHOWN;
    return h('section', { className: 'wm-col', 'data-col': p.id, 'aria-labelledby': 'wm-h-' + p.id },
      h('header', { className: 'wm-col-head' },
        h('h2', { id: 'wm-h-' + p.id }, p.title),
        p.error && !items.length ? null : h('span', { className: 'wm-count', 'aria-label': items.length + ' items' }, items.length)),
      p.error && !items.length
        ? h('div', { className: 'wm-state wm-failed', role: 'status' }, h('b', null, p.failTitle), h('span', null, p.error + '. ' + p.failNext))
        : items.length
          ? h('div', { className: 'wm-list' }, items.slice(0, SHOWN).map(it => h(Item, Object.assign({ key: it.key }, it))),
              extra > 0 && h('button', { type: 'button', className: 'wm-more', onClick: p.onMore }, extra + ' more ›'),
              p.error && h('p', { className: 'wm-stale' }, 'Last known: ' + p.error + '.'))
          : p.loading
            ? h('div', { className: 'wm-state', role: 'status' }, h('span', null, 'Reading…'))
            : h('div', { className: 'wm-state' }, h('b', null, p.emptyTitle), h('span', null, p.emptyNext)),
      p.footer);
  }

  function WhoseMove(p) {
    const api = p.api || window.fetch.bind(window);
    const active = p.active !== false;
    const agent = p.agentName || 'Friday';
    const now = new Date(p.clock || Date.now());
    const since = (() => { const d = new Date(now); d.setHours(0, 0, 0, 0); return Math.floor(d.getTime() / 1000); })();

    const needs = usePoll(api, '/api/lanes/needs-you', 30000, active);
    const work = usePoll(api, '/api/lanes/activity', 10000, active);
    const net = usePoll(api, '/api/system/network-status', 30000, active);
    const queued = Number(net.data && net.data.queued) || 0;
    const held = usePoll(api, queued > 0 ? '/api/system/offline-queue' : null, 30000, active);
    const done = usePoll(api, '/api/ledger?since=' + since + '&limit=60', 60000, active);

    const openTray = () => window.dispatchEvent(new CustomEvent('friday:needs-you'));
    const openWs = target => p.onOpenWorkspace && p.onOpenWorkspace(target);

    // Your move
    const approvals = Array.isArray(p.approvals) ? p.approvals : [];
    const choices = needs.data && Array.isArray(needs.data.others) ? needs.data.others : [];
    const yours = approvals.map(a => ({
      key: 'a:' + a.approval_id, tone: 'yours', title: a.title || 'A decision waits for you',
      meta: a.action_description || a.description || 'Open it to read the whole card', onClick: openTray, hint: 'Open it in Needs you'
    })).concat(choices.map(c => ({
      key: 'c:' + c.id, tone: 'yours', title: c.title || 'A choice waits for you', meta: c.body || '',
      onClick: c.target && c.target.workspace ? () => openWs(c.target) : openTray
    })));

    // Friday's move
    const tasks = work.data && Array.isArray(work.data.tasks) ? work.data.tasks : [];
    const paused = net.data && Array.isArray(net.data.paused) ? net.data.paused : [];
    const heldItems = held.data && Array.isArray(held.data.items) ? held.data.items : [];
    const offline = net.data && net.data.network && net.data.network.status === 'offline';
    const heldNames = paused.map(x => x.what || x.service).filter(Boolean).concat(heldItems.map(heldName));
    const heldCount = paused.length + queued;
    const fridays = tasks.filter(t => t.status !== 'done' && t.status !== 'complete').map(t => ({
      key: 't:' + t.id, tone: 'friday', title: t.label || t.kind || 'Working',
      meta: [t.model, t.seat_is_local === true ? 'on this PC' : t.seat_is_local === false ? 'in the cloud' : '', t.status === 'running' ? '' : t.status === 'queued' ? 'waiting its turn' : t.status].filter(Boolean).join(' · '),
      onClick: t.workspace ? () => openWs(t.workspace) : null
    }));
    if (heldCount > 0) fridays.push({
      key: 'held', tone: 'held', title: 'Held until you are online · ' + heldCount,
      meta: (heldNames.length ? heldNames.slice(0, 3).join(' · ') + (heldNames.length > 3 ? ' · and ' + (heldNames.length - 3) + ' more' : '') + '. ' : (held.error ? 'The names could not be read. ' : 'Reading their names… ')) + 'They resume by themselves.'
    });

    // Done today
    const entries = done.data && Array.isArray(done.data.entries) ? done.data.entries : [];
    const dones = entries.filter(e => Number(e.t) >= since).map(e => {
      const f = e.fields || {};
      return {
        key: 'r:' + e.seq, tone: 'done', title: e.plain || e.label || 'Done',
        meta: [who(e.principal, agent), where(f.provider), clock(e.t)].filter(Boolean).join(' · '),
        onClick: p.onOpenReceipts, hint: 'Open receipts'
      };
    });

    const hour = now.getHours();
    const date = now.toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' });
    return h('div', { className: 'wm', 'data-testid': 'whose-move' },
      h('header', { className: 'wm-head' },
        h('div', { className: 'wm-eyebrow' }, date + ' · ' + partOfDay(hour)),
        h('h1', null, heading(yours.length, hour)),
        offline && h('p', { className: 'wm-sub' }, 'Offline. ' + agent + ' answers from this PC; anything that needs the internet waits and resumes by itself.')),
      h('div', { className: 'wm-cols' },
        h(Column, {
          id: 'yours', title: 'Your move', items: yours, loading: false, error: needs.error && !approvals.length ? needs.error : '',
          emptyTitle: 'Nothing needs you.', emptyNext: 'When ' + agent + ' needs a yes or a choice, it waits here.',
          failTitle: 'Choices could not be read', failNext: 'Approvals still arrive in Needs you, top right',
          onMore: openTray
        }),
        h(Column, {
          id: 'friday', title: agent + "'s move", items: fridays, loading: !work.data && !work.error, error: work.error,
          emptyTitle: agent + ' is free.', emptyNext: 'Ask for something below, or say it.',
          failTitle: 'Her work could not be read', failNext: 'Activity has the full record; this column tries again in a moment',
          onMore: p.onOpenActivity
        }),
        h(Column, {
          id: 'done', title: 'Done today', items: dones, loading: !done.data && !done.error, error: done.error,
          emptyTitle: 'Nothing done yet today.', emptyNext: 'Every finished thing leaves a receipt here.',
          failTitle: 'Receipts could not be read', failNext: 'Open Activity to check the ledger',
          onMore: p.onOpenReceipts,
          footer: dones.length > 0 && h('button', { type: 'button', className: 'wm-link', onClick: p.onOpenReceipts }, 'All receipts ›')
        })));
  }

  window.FridayWhoseMove = WhoseMove;
  window.FridayWhoseMove._heading = heading;
  window.FridayWhoseMove._who = who;
  window.FridayWhoseMove._where = where;
})();
