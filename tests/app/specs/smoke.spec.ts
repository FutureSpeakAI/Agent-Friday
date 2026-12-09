/**
 * SMOKE TIER — must stay fast, because a suite that is slow is a suite that
 * does not get run. Everything here answers one question: if I opened Friday
 * right now, would it work at all?
 */
import { test, expect } from '../fixtures';
import { bootApp, openApp, attachShot, apiJson, dockButton, BASE } from '../harness';
import { assertImagesDecoded, assertRenderedOnce } from '../liveness';
import { settle } from '../helpers/settle';
import { isNoise } from '../helpers/console_noise';

test.describe('Smoke — does the app work at all', () => {

  /**
   * The single most important test in this repository.
   *
   * Nothing else matters if this fails, and on 2026-08-17 it does: the app
   * serves a blank page. Roughly 2,400 python test files pass while it does,
   * because none of them open the app.
   */
  test('the app actually renders when you open it', async ({ page }, info) => {
    await bootApp(page);
    // The desktop redesign's sidebar replaced the dock.
    const dock = await page.locator('[data-testid="shell-sidebar"] [data-workspace]').count();
    expect(dock, `The app mounted but the sidebar has ${dock} workspaces — a person has nothing to click.`)
      .toBeGreaterThanOrEqual(4);
    await attachShot(page, info, 'app-on-open.png');
  });

  test('opening the app logs no uncaught errors', async ({ page }) => {
    const w = await bootApp(page);
    await settle(page, { quietMs: 1000, timeout: 10000 });
    // Ignore noise we do not control: WebGL driver warnings, favicon 404s, and the runner's own socket-buffer fault.
    const real = w.errors.filter(e => !isNoise(e));
    expect(
      real,
      `The browser reported ${real.length} error(s) just from opening the app:\n  ` + real.join('\n  '),
    ).toEqual([]);
  });

  test('every workspace in the sidebar can be reached', async ({ page }) => {
    await bootApp(page);
    const side = page.locator('[data-testid="shell-sidebar"]');
    const names = await side.locator('[data-workspace] .fs-nav-label').allTextContents();
    expect(names.length, 'The sidebar rendered no named workspaces.').toBeGreaterThan(4);
    for (const n of names) {
      await expect(dockButton(page, n), `Workspace "${n}" is not reachable from the sidebar.`).toHaveCount(1);
    }
    // The rest are one click away.
    await expect(side.getByRole('button', { name: 'All workspaces ›', exact: true })).toHaveCount(1);
  });

  /** Motivated by a home icon that rendered twice. */
  test('no workspace is listed twice in the sidebar', async ({ page }) => {
    await bootApp(page);
    const ids = await page.locator('[data-testid="shell-sidebar"] [data-workspace]').evaluateAll(
      els => els.map(e => e.getAttribute('data-workspace')!));
    expect(ids.length, 'The sidebar rendered no workspaces.').toBeGreaterThan(4);
    const dupes = ids.filter((n, i) => ids.indexOf(n) !== i);
    expect([...new Set(dupes)],
      `These workspaces appear more than once in the sidebar: ${[...new Set(dupes)].join(', ')}.`)
      .toEqual([]);
  });

  /** A broken-image glyph is in the DOM exactly like a good image is. */
  test('every image on the first screen actually loads', async ({ page }) => {
    await bootApp(page);
    await settle(page, { quietMs: 1000, timeout: 8000 });
    await assertImagesDecoded(page, 'body', 'The first screen a person sees');
  });

  test('the APIs the first screen depends on all answer', async ({ page }) => {
    for (const path of ['/api/jobs', '/api/creations', '/api/models', '/api/tasks', '/api/system']) {
      const res = await page.request.get(BASE + path);
      expect(res.status(), `GET ${path} answered HTTP ${res.status()}; the screen that uses it will be empty.`).toBe(200);
    }
  });
});
