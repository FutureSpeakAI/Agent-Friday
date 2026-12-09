/* Behavioural check of the redesigned desktop shell (UI redesign 1.1, 2.1,
 * 2.3, 2.4, 3.1, 5.2) against scripts/preview_spatial_desktop.cjs: synthetic
 * data, loopback only, no model, no Friday home. Writes frames to OUT.
 *
 *   node scripts/check_redesign_shell.cjs <out-dir>
 *   env: FRIDAY_CHECK_ROOT  the checkout to serve (default: this one)
 *        PLAYWRIGHT_MODULE  path to the playwright package to require
 *        FRIDAY_TEST_BROWSER_EXECUTABLE  the dedicated test browser
 *
 * Exit 0 only when every check passed; each check prints PASS or FAIL.
 */
'use strict';
const path = require('node:path');
const fs = require('node:fs');
const os = require('node:os');
const { spawn } = require('node:child_process');
const assert = require('node:assert/strict');

const root = path.resolve(process.env.FRIDAY_CHECK_ROOT || path.join(__dirname, '..'));
const out = path.resolve(process.argv[2] || path.join(os.tmpdir(), 'friday-redesign-frames'));
const rel = path.relative(root, out);
assert.ok(rel.startsWith('..') || path.isAbsolute(rel), 'Frames stay outside the repository');
fs.mkdirSync(out, { recursive: true });
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const exe = process.env.FRIDAY_TEST_BROWSER_EXECUTABLE;
assert.ok(exe && path.isAbsolute(exe) && fs.statSync(exe).isFile(), 'Set FRIDAY_TEST_BROWSER_EXECUTABLE to the dedicated test browser');

function serve(port, scene) {
  return new Promise((resolve, reject) => {
    const env = Object.assign({}, process.env, { FRIDAY_DESIGN_PORT: String(port), FRIDAY_PREVIEW_SCENE: scene });
    const child = spawn(process.execPath, [path.join(root, 'scripts', 'preview_spatial_desktop.cjs')], { env, stdio: ['ignore', 'pipe', 'pipe'] });
    const t = setTimeout(() => reject(new Error('preview server did not start')), 15000);
    child.stdout.on('data', b => { if (String(b).includes('Design preview:')) { clearTimeout(t); resolve(child); } });
    child.on('exit', c => reject(new Error('preview server exited ' + c)));
  });
}

const results = [];
async function check(name, fn) {
  try { await fn(); results.push([name, 'PASS']); console.log('PASS', name); }
  catch (e) { results.push([name, 'FAIL', e.message]); console.log('FAIL', name, '-', e.message.split('\n')[0]); }
}

async function page(browser, port, w, h) {
  const p = await browser.newPage({ viewport: { width: w, height: h }, reducedMotion: 'reduce' });
  const errors = [];
  p.on('pageerror', e => errors.push(e.message));
  await p.addInitScript(() => { localStorage.setItem('friday.display-style.v1', 'simple'); });
  await p.goto('http://127.0.0.1:' + port + '/');
  await p.waitForSelector('[data-testid="friday-top-bar"]', { timeout: 30000 });
  await p.waitForTimeout(2500);
  return { p, errors };
}

(async () => {
  assert.ok(os.freemem() > 2.5 * 1073741824, 'At least 2.5 GB free is required');
  const browser = await chromium.launch({ executablePath: exe, headless: true, args: ['--enable-unsafe-swiftshader'] });
  const online = await serve(3195, 'evening'), offline = await serve(3196, 'offline');
  try {
    const { p, errors } = await page(browser, 3195, 1440, 900);

    await check('the bar holds who is answering, Laya, need you, Search and Settings', async () => {
      for (const id of ['shell-who', 'shell-laya', 'ws-tab-approvals', 'shell-search', 'shell-settings'])
        assert.ok(await p.locator('[data-testid="' + id + '"]').isVisible(), id + ' visible');
      assert.match(await p.locator('[data-testid="shell-who"]').innerText(), /Bonsai2 · on this PC/);
      assert.match(await p.locator('[data-testid="ws-tab-approvals"]').innerText(), /^1 needs you$/);
    });
    await check('what left the bar is not in it', async () => {
      const bar = p.locator('[data-testid="friday-top-bar"]');
      for (const gone of ['.top-bar-clock', '[aria-label="Open notifications"]', '[aria-label="Open Quick Draft"]', '.fx-switcher', '.fx-shell-entry'])
        assert.equal(await bar.locator(gone).count(), 0, gone);
      assert.doesNotMatch(await bar.innerText(), /● LIVE|OFFLINE MODE|DEGRADED/);
    });
    await check('no dock; the sidebar has Today, Activity and six workspaces', async () => {
      assert.equal(await p.locator('.dock').count(), 0, 'dock');
      const side = p.locator('[data-testid="shell-sidebar"]');
      assert.ok(await side.isVisible());
      assert.equal(await side.locator('[data-workspace]').count(), 6);
      for (const t of ['New chat', 'Today', 'Activity', 'Settings']) assert.ok(await side.getByText(t, { exact: true }).isVisible(), t);
    });
    await check('Home is Whose Move, beside the sidebar', async () => {
      const wm = p.locator('[data-testid="whose-move"]');
      assert.ok(await wm.isVisible());
      assert.equal(await wm.locator('h1').innerText(), 'Two moves are yours.');
      assert.equal(await wm.locator('.wm-col').count(), 3);
      const side = await p.locator('[data-testid="shell-sidebar"]').boundingBox();
      const main = await p.locator('.fx-main').boundingBox();
      assert.ok(main.x >= side.x + side.width, 'Home starts after the sidebar (' + main.x + ' vs ' + (side.x + side.width) + ')');
      assert.equal(await p.locator('[data-friday-cards-toggle]').isVisible().catch(() => false), false, 'stage cards button hidden');
    });
    await check('a pending card opens the one Needs you tray, not a popup', async () => {
      assert.ok(await p.locator('[role="dialog"][aria-label="Needs you"]').isVisible(), 'tray open');
      assert.equal(await p.locator('[data-testid="approval-popup"]').count(), 0, 'no popup');
      await p.screenshot({ path: path.join(out, '10_home_tray_1440.png') });
      await p.locator('[role="dialog"][aria-label="Needs you"] button[aria-label="Close"]').click();
      await p.waitForTimeout(300);
      await p.screenshot({ path: path.join(out, '11_home_1440.png') });
    });
    await check('Escape closes the Needs you tray', async () => {
      if (!(await p.locator('.ws-tab-drawer').count())) await p.locator('[data-testid="ws-tab-approvals"]').click();
      await p.locator('.ws-tab-drawer').waitFor();
      await p.keyboard.press('Escape');
      await p.waitForTimeout(200);
      assert.equal(await p.locator('.ws-tab-drawer').count(), 0, 'the tray closed');
      assert.match(await p.locator('[data-testid="ws-tab-approvals"]').innerText(), /1 needs you/);
    });
    await check('Ctrl K finds a Settings page by what is on it ("wake word" -> Voice)', async () => {
      await p.keyboard.press('Control+k');
      await p.keyboard.type('wake word');
      await p.waitForTimeout(300);
      const hit = p.locator('.cmd-palette').getByText('Settings: Voice');
      assert.ok(await hit.isVisible(), 'the Voice page is offered');
      await p.keyboard.press('Enter');
      await p.waitForTimeout(1200);
      assert.ok(await p.locator('.st-root').first().isVisible(), 'Settings opened');
      const active = await p.locator('.st-root .active, .st-root [aria-current]').allInnerTexts();
      assert.ok(active.some(t => t.trim().startsWith('Voice')), 'on the Voice page: ' + active.slice(0, 3));
      await p.goto('http://127.0.0.1:3195/');
      await p.waitForTimeout(2500);
    });
    await check('the status flyout opens from who is answering', async () => {
      await p.locator('[data-testid="shell-who"]').click();
      const fly = p.locator('[data-testid="shell-flyout"]');
      assert.ok(await fly.isVisible());
      for (const t of ['Answering', 'Scene and avatar', 'All settings', 'Doctor']) assert.ok(await fly.getByText(t, { exact: true }).isVisible(), t);
      const box = await fly.boundingBox();
      assert.ok(box.x + box.width <= 1440 && box.y >= 36, 'flyout inside the window under the bar');
      await p.screenshot({ path: path.join(out, '12_flyout_1440.png') });
      await p.keyboard.press('Escape');
      assert.equal(await fly.count(), 0, 'Escape closes it');
    });
    await check('the gear opens Settings itself', async () => {
      await p.locator('[data-testid="shell-settings"]').click();
      await p.waitForTimeout(1200);
      assert.equal(await p.locator('.settings-panel').count(), 0, 'no Quick Settings panel');
      assert.ok(await p.locator('.st-root').first().isVisible(), 'Settings is showing');
      await p.screenshot({ path: path.join(out, '13_settings_1440.png') });
    });
    await check('owner-only switches carry "Only you" (Voice: room approvals; Laya: tool routing, safe writes)', async () => {
      const tab = async (name) => {
        await p.locator('.st-root button').filter({ hasText: new RegExp('^\\s*' + name) }).first().click();
        await p.waitForTimeout(900);
        return p.locator('[data-only-you]').evaluateAll(els => els.map(e => e.dataset.onlyYou).sort());
      };
      assert.deepEqual(await tab('Voice'), ['voice_room_approvals_require_name']);
      assert.deepEqual(await tab('Laya'), ['chat_tool_routing', 'laya_safe_writes']);
      const mark = p.locator('[data-only-you="laya_safe_writes"]');
      const color = await mark.evaluate(e => getComputedStyle(e).color);
      assert.notEqual(color, 'rgba(0, 0, 0, 0)', 'the mark has a colour');
      await mark.scrollIntoViewIfNeeded();
      await p.keyboard.press('Escape');
      await p.screenshot({ path: path.join(out, '16_settings_only_you_1440.png') });
    });
    await check('no page errors at 1440', async () => { assert.deepEqual(errors, []); });
    await p.close();

    await check('the sidebar follows the owner\'s dock: their order, never a hidden one', async () => {
      const q = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
      await q.addInitScript(() => { localStorage.setItem('friday.display-style.v1', 'simple'); });
      await q.route(/\/api\/settings(\?|$)/, async route => {
        if (route.request().method() !== 'GET') return route.continue();
        const r = await route.fetch(); const d = await r.json();
        const s = d.settings || d;
        s.dock_custom = { order: ['library', 'messages', 'news', 'calendar'], hidden: ['news'] };
        await route.fulfill({ response: r, json: d });
      });
      await q.goto('http://127.0.0.1:3195/');
      await q.waitForSelector('[data-testid="shell-sidebar"] [data-workspace]', { timeout: 30000 });
      await q.waitForTimeout(1500);
      const ids = await q.locator('[data-testid="shell-sidebar"] [data-workspace]').evaluateAll(els => els.map(e => e.dataset.workspace));
      assert.deepEqual(ids.slice(0, 3), ['library', 'messages', 'calendar'], 'their order first: ' + ids);
      assert.ok(!ids.includes('news'), 'news is hidden: ' + ids);
      assert.ok(ids.length <= 10, 'ten at most');
      await q.close();
    });
    const narrow = await page(browser, 3195, 1280, 800);
    await check('the bar never overflows at 1280', async () => {
      const m = await narrow.p.evaluate(() => { const b = document.querySelector('[data-testid="friday-top-bar"]'); return { sw: b.scrollWidth, cw: b.clientWidth, over: b.dataset.overflowCount || '0' }; });
      assert.ok(m.sw <= m.cw + 1, 'scrollWidth ' + m.sw + ' > ' + m.cw);
      assert.equal(m.over, '0', 'controls tucked into overflow');
      await narrow.p.screenshot({ path: path.join(out, '14_home_1280.png') });
    });
    await narrow.p.close();

    const off = await page(browser, 3196, 1440, 900);
    await check('offline: one chip, held work listed by name, Cancel removes one', async () => {
      const chip = off.p.locator('[data-testid="shell-offline"]');
      assert.match(await chip.innerText(), /^Offline · on this PC · 3 held$/);
      const font = l => l.evaluate(e => getComputedStyle(e).fontFamily + ' ' + getComputedStyle(e).fontSize);
      assert.equal(await font(chip), await font(off.p.locator('[data-testid="shell-who"]')), 'the offline chip is set like the other chips');
      await chip.click();
      const held = off.p.locator('[data-testid="shell-held"]');
      await held.getByText('News refresh', { exact: true }).waitFor();
      for (const t of ['Morning news refresh', 'News refresh', 'Weekly cloud summary']) assert.ok(await held.getByText(t, { exact: true }).isVisible(), t);
      await off.p.screenshot({ path: path.join(out, '15_offline_held_1440.png') });
      await held.getByRole('button', { name: 'Cancel News refresh' }).click();
      await held.getByText('News refresh', { exact: true }).waitFor({ state: 'detached' });
      assert.ok(await held.getByText('Weekly cloud summary', { exact: true }).isVisible());
    });
    await check('offline: Whose Move names what is held', async () => {
      const col = off.p.locator('.wm-col[data-col="friday"]');
      assert.match(await col.innerText(), /Held until you are online · \d+/);
      assert.match(await col.innerText(), /Morning news refresh/);
    });
    await check('no page errors offline', async () => { assert.deepEqual(off.errors, []); });
    await off.p.close();
  } finally {
    await browser.close();
    online.kill(); offline.kill();
  }
  fs.writeFileSync(path.join(out, 'results.json'), JSON.stringify({ root, results }, null, 1));
  const failed = results.filter(r => r[1] !== 'PASS').length;
  console.log(results.length - failed + ' passed, ' + failed + ' failed');
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error(e); process.exit(2); });
