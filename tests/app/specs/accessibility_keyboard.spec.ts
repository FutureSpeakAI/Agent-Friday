// Accessibility, slice AX1 (north star §33.1 and §34.14; burn-down BD-21): the desktop can be reached and
// used by keyboard alone, focus can always be seen, the system's reduced-motion and high-contrast choices are
// honoured, and the structure a screen reader announces names its parts.
//
// SCRATCH server only (FRIDAY_BASE must be set; the live :3000 is refused). Writes are answered by the test,
// so nothing is stored and no model is asked anything.
import { test, expect, type Page } from '../fixtures';
import { BASE, openApp } from '../harness';

test.skip(!process.env.FRIDAY_BASE || /:3000(\/|$)/.test(process.env.FRIDAY_BASE || ''),
  'set FRIDAY_BASE to a scratch server (never the live :3000)');
test.use({ viewport: { width: 1440, height: 900 } });

const json = (body: unknown) => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

/** The desktop, set up, with every write answered here and the chat endpoints recorded. */
async function desktop(page: Page): Promise<string[]> {
  const sent: string[] = [];
  await page.route('**/*', r => (r.request().method() === 'GET' ? r.fallback() : r.fulfill(json({ status: 'ok' }))));
  await page.route('**/api/setup/status', r => r.fulfill(json({ initialized: true })));
  await page.route(/\/api\/chat(\/stream)?(\?.*)?$/, r => {
    if (r.request().method() === 'POST') sent.push(r.request().postData() || '');
    return r.fulfill(json({ status: 'ok', response: 'ok' }));
  });
  await openApp(page);
  return sent;
}

/** What the focused element shows: its outline or the ring drawn as a shadow. */
async function focusRing(page: Page) {
  return page.evaluate(() => {
    const el = document.activeElement as HTMLElement | null;
    if (!el || el === document.body) return null;
    const cs = getComputedStyle(el);
    return { tag: el.tagName, cls: String(el.className || ''), outline: cs.outlineStyle,
             width: parseFloat(cs.outlineWidth || '0'), shadow: cs.boxShadow };
  });
}

test('the first Tab stop skips straight to the app', async ({ page }) => {
  await desktop(page);
  // From the top of the page: the desktop may already have put focus in the
  // chat box, so start where a fresh Tab sequence starts, before the first
  // element (a point that is not itself a Tab stop), then press Tab.
  await page.evaluate(() => {
    const top = document.createElement('span');
    top.id = 'ax-top-of-page';
    top.tabIndex = -1;
    document.body.insertBefore(top, document.body.firstChild);
    top.focus();
  });
  await page.keyboard.press('Tab');
  const skip = page.locator('a.skip-link');
  await expect(skip, 'the first thing Tab reaches is the skip link').toBeFocused();
  await expect(skip).toBeVisible();
  await page.keyboard.press('Enter');
  await expect(page.locator('#ui-inner')).toBeFocused();
});

// The desktop redesign replaced the dock (nav "Workspaces", aria-pressed per
// button) with the sidebar: a <nav> named "Desktop" whose items are real
// buttons, and the workspace in front is marked aria-current="page".
test('the sidebar is a named navigation, every item has a name and the front workspace says so', async ({ page }) => {
  await desktop(page);
  const nav = page.getByRole('navigation', { name: 'Desktop' });
  await expect(nav).toBeVisible();
  const buttons = nav.locator('.fs-nav-item');
  const n = await buttons.count();
  expect(await nav.locator('[data-workspace]').count(), 'the sidebar has workspaces').toBeGreaterThanOrEqual(4);
  for (let i = 0; i < n; i++) {
    await expect(buttons.nth(i), 'sidebar item ' + i + ' has an accessible name').toHaveAccessibleName(/\S/);
    expect(await buttons.nth(i).evaluate(b => b.tagName), 'sidebar item ' + i + ' is a real button').toBe('BUTTON');
  }
  const first = nav.locator('[data-workspace]').first();
  await first.click();
  await expect(first, 'the workspace in front says so').toHaveAttribute('aria-current', 'page');
  await expect(nav.locator('[aria-current="page"]'), 'only one item is current').toHaveCount(1);
});

test('a workspace opens from the keyboard, and the focused item shows a focus ring', async ({ page }) => {
  await desktop(page);
  const btn = page.getByRole('navigation', { name: 'Desktop' }).locator('[data-workspace]:not([data-open="true"])').first();
  const ws = await btn.getAttribute('data-workspace');
  await page.keyboard.press('Tab');                       // the skip link: keyboard focus from here on
  await btn.focus();
  const ring = await focusRing(page);
  expect(ring, 'a sidebar item took focus').not.toBeNull();
  expect(ring!.outline !== 'none' && ring!.width > 0, 'the focused sidebar item shows an outline: ' + JSON.stringify(ring)).toBeTruthy();
  await page.keyboard.press('Enter');
  const item = page.locator(`[data-testid="shell-sidebar"] [data-workspace="${ws}"]`);
  await expect(item).toHaveAttribute('aria-current', 'page');
  await expect(item).toHaveAttribute('data-open', 'true');
});

/** Every key keeps the page's main thread busy for `ms` before it lands. On the Windows CI runner the
 *  desktop's always-running scene did that by itself: 0.6-3 s a key in the failing traces. */
async function slowKeys(page: Page, ms: number) {
  await page.evaluate(busy => {
    window.addEventListener('keydown', () => {
      const t = performance.now();
      while (performance.now() - t < busy) { /* the page is busy */ }
    }, true);
  }, ms);
}

const MESSAGE = 'keyboard-only hello';

/** Ctrl+/ to the chat field, the message typed key by key, Enter to send it.
 *
 *  The typing is retried by count, not inside a fixed time window. On the Windows CI runner each key took
 *  0.6-3 s to land (the desktop's scene keeps the page busy), so the 19 keys of the message outran the
 *  20 s window they used to share with Ctrl+A and Backspace. The field already held the right text when
 *  the window closed (traces of runs 41277864326 and 41240441309). The checks are the same as before: the
 *  focused chat field holds the whole message, and Enter sends it. */
async function sendByKeyboard(page: Page, sent: string[], message = MESSAGE) {
  const inChatField = () => page.evaluate(() => !!document.activeElement && document.activeElement.hasAttribute('data-chat-input'));
  // Ctrl+/ opens the chat tray and puts the cursor in it; asked again until it lands (the tray mounts first).
  await expect(async () => {
    if (!(await inChatField())) await page.keyboard.press('Control+/');
    expect(await inChatField(), 'Ctrl+/ puts the cursor in a chat field').toBe(true);
  }).toPass({ timeout: 60_000 });
  // Typed into the field that has focus; typed again (up to three times) if the tray re-rendered under the keys.
  const box = page.locator('[data-chat-input]:focus');
  for (let attempt = 1; attempt <= 3; attempt++) {
    if (!(await inChatField())) await page.keyboard.press('Control+/');
    await page.keyboard.press('Control+A');
    await page.keyboard.press('Backspace');
    await page.keyboard.type(message);
    if (await expect(box).toHaveValue(message, { timeout: 10_000 }).then(() => true, () => false)) break;
  }
  await expect(box, 'the focused chat field holds the typed message').toHaveValue(message);
  await page.keyboard.press('Enter');
  await expect.poll(() => sent.some(b => b.includes(message)),
    { message: 'Enter sent the message', timeout: 30_000 }).toBeTruthy();
}

test('a message is written and sent with the keyboard alone', async ({ page }) => {
  const sent = await desktop(page);
  await sendByKeyboard(page, sent);
});

test('a message is written and sent with the keyboard alone when every key keeps the page busy 1.5 s', async ({ page }) => {
  test.setTimeout(240_000);
  const sent = await desktop(page);
  await slowKeys(page, 1500);
  await sendByKeyboard(page, sent);
});

test('in Windows high-contrast mode the focus ring is drawn in the system highlight', async ({ page }) => {
  await page.emulateMedia({ forcedColors: 'active' });
  await desktop(page);
  await page.keyboard.press('Tab');
  await page.locator('[data-testid="shell-sidebar"] .fs-nav-item').first().focus();
  const ring = await focusRing(page);
  expect(ring && ring.outline !== 'none' && ring.width >= 2, 'a visible focus ring in forced colours: ' + JSON.stringify(ring)).toBeTruthy();
});

test('arrow keys move through a radio group and pick, and the scene does not take them', async ({ page }) => {
  await desktop(page);
  await page.evaluate(() => {
    const w = window as any;
    w.__sceneSteps = 0;
    if (w.fridayVibe) {
      w.fridayVibe.nextStructure = () => { w.__sceneSteps++; };
      w.fridayVibe.prevStructure = () => { w.__sceneSteps++; };
    }
    const g = document.createElement('div');
    g.setAttribute('role', 'radiogroup');
    g.setAttribute('aria-label', 'Probe');
    g.id = 'ax3-probe';
    ['a', 'b', 'c'].forEach((v, i) => {
      const r = document.createElement('div');
      r.setAttribute('role', 'radio');
      r.tabIndex = 0;
      r.id = 'ax3-' + v;
      r.textContent = v;
      r.setAttribute('aria-checked', i === 0 ? 'true' : 'false');
      r.addEventListener('click', () => {
        g.querySelectorAll('[role="radio"]').forEach(x => x.setAttribute('aria-checked', String(x === r)));
      });
      g.appendChild(r);
    });
    document.body.appendChild(g);
    (document.getElementById('ax3-a') as HTMLElement).focus();
  });
  await expect(page.locator('#ax3-a')).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await expect(page.locator('#ax3-b')).toBeFocused();
  await expect(page.locator('#ax3-b')).toHaveAttribute('aria-checked', 'true');
  await page.keyboard.press('ArrowRight');
  await expect(page.locator('#ax3-c')).toHaveAttribute('aria-checked', 'true');
  await page.keyboard.press('ArrowDown');          // wraps
  await expect(page.locator('#ax3-a')).toBeFocused();
  await page.keyboard.press('End');
  await expect(page.locator('#ax3-c')).toBeFocused();
  await page.keyboard.press('ArrowLeft');
  await expect(page.locator('#ax3-b')).toHaveAttribute('aria-checked', 'true');
  expect(await page.evaluate(() => (window as any).__sceneSteps), 'the 3D scene took arrow keys from the radios').toBe(0);
});

test('a radio group that handles its own arrows keeps them (the display-style picker previews, never commits)', async ({ page }) => {
  await desktop(page);
  const clicks = await page.evaluate(() => {
    const g = document.createElement('div');
    g.setAttribute('role', 'radiogroup');
    const counts = { click: 0 };
    ['x', 'y'].forEach((v, i) => {
      const r = document.createElement('button');
      r.setAttribute('role', 'radio');
      r.id = 'ax3-own-' + v;
      r.setAttribute('aria-checked', String(i === 0));
      r.addEventListener('click', () => { counts.click++; });
      r.addEventListener('keydown', e => { if (e.key === 'ArrowDown') e.preventDefault(); });
      g.appendChild(r);
    });
    document.body.appendChild(g);
    (window as any).__ownCounts = counts;
    (document.getElementById('ax3-own-x') as HTMLElement).focus();
    return counts.click;
  });
  expect(clicks).toBe(0);
  await expect(page.locator('#ax3-own-x')).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await expect(page.locator('#ax3-own-x'), 'its own handler kept the key').toBeFocused();
  expect(await page.evaluate(() => (window as any).__ownCounts.click), 'nothing was clicked for it').toBe(0);
});
