import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {expect, test, type Frame, type Page} from '@playwright/test';

const deadlineUtc = '2040-01-01T00:00:10Z';
const deadline = Date.parse(deadlineUtc);
const anchor = deadline - 10_000;
const margin = 25;
const digest = createHash('sha256').update(deadlineUtc, 'ascii').digest('hex');
const topUrl = 'http://127.0.0.1/cutoff-fixture/top';
const leafUrl = 'http://127.0.0.1/cutoff-fixture/leaf';
const target = {document: 'synthetic target', control: 'post'};

type Handshake = {
  version: number;
  deadline_sha256: string;
  target: typeof target;
  expected_frames: string[];
  armed_frames: string[];
};

declare global {
  interface Window {
    __balootCutoffGuard: {
      read(): {document_id: string; armed: boolean};
      observations(): {type: string; state: string; reason: string | null; blocked: boolean; remaining_ms: number}[];
    };
    setCutoffTestClock(wall: number, elapsed: number): void;
    cutoffTestEvents: string[];
    cutoffTestReady: boolean;
  }
}

const fixture = `<!doctype html>
  <form action="/cutoff-fixture/posted" method="post">
    <input name="required" required value="synthetic">
    <button>Post</button>
  </form>
  <script>
    window.cutoffTestEvents = [];
    for (const type of ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'touchstart', 'touchend',
                        'click', 'auxclick', 'keydown', 'keyup', 'submit', 'invalid']) {
      window.addEventListener(type, event => {
        cutoffTestEvents.push('window:' + type);
        if (type === 'submit') event.preventDefault();
      }, {capture: true});
    }
    document.querySelector('button').onclick = () => cutoffTestEvents.push('post');
    window.cutoffTestReady = false;
    addEventListener('test-ready', () => { window.cutoffTestReady = true; }, {once: true});
  </script>`;

let initScript: string;
let readHandshake: (page: Page, target: object, version: number, digest: string) => Promise<Handshake | null>;

test.describe.configure({timeout: 60_000, retries: 0});

test.beforeAll(() => {
  const output = execFileSync('python', ['-P', '-c', `
import json
import sys
from baloot_platform.publishing.cutoff_guard import cutoff_handshake_script, render_cutoff_init_script
print(json.dumps([render_cutoff_init_script(sys.argv[1], uncertainty_ms=int(sys.argv[2])), cutoff_handshake_script()]))
`, deadlineUtc, String(margin)], {encoding: 'utf8'});
  const [init, collector] = JSON.parse(output) as [string, string];
  initScript = init;
  readHandshake = new Function(`return ${collector}`)();
});

async function openFixture(page: Page, missingGuard = false) {
  await page.route('**/cutoff-fixture/**', async route => {
    const path = new URL(route.request().url()).pathname;
    const body = path.endsWith('/top')
      ? '<iframe src="http://localhost/cutoff-fixture/middle" width="400" height="300"></iframe>'
      : path.endsWith('/middle') ? `<iframe src="${leafUrl}"></iframe>` : fixture;
    await route.fulfill({contentType: 'text/html', body});
  });
  await page.addInitScript({content: `
    (() => {
      let wall = ${anchor};
      let elapsed = location.search === '?rolled-back' ? ${deadline - anchor} : 0;
      Date.now = () => wall;
      Object.defineProperties(performance, {timeOrigin: {value: ${anchor}}, now: {value: () => elapsed}});
      window.setCutoffTestClock = (nextWall, nextElapsed) => { wall = nextWall; elapsed = nextElapsed; };
    })();
    if (!(${missingGuard} && location.pathname.endsWith('/leaf') && !location.search)) {
      ${initScript}
    }
  `});
  await page.goto(topUrl);
  expect(page.frames()).toHaveLength(3);
  return page.frames().find(frame => frame.url() === leafUrl)!;
}

function setClock(frame: Frame, wall: number, elapsed = wall - anchor) {
  return frame.evaluate(([wall, elapsed]) => window.setCutoffTestClock(wall, elapsed), [wall, elapsed]);
}

function events(frame: Frame) {
  return frame.evaluate(() => window.cutoffTestEvents);
}

function observations(frame: Frame) {
  return frame.evaluate(() => window.__balootCutoffGuard.observations());
}

test('allows the tick before cutoff and stops activation at and after cutoff', async ({page}) => {
  const frame = await openFixture(page);
  const click = () => frame.locator('button').evaluate((button: HTMLButtonElement) => button.click());
  await setClock(frame, deadline - 1);
  await click();
  expect(await events(frame)).toEqual(['window:click', 'post', 'window:submit']);
  for (const time of [deadline, deadline + 1]) {
    await setClock(frame, time);
    await click();
  }
  expect(await events(frame)).toEqual(['window:click', 'post', 'window:submit']);
  expect((await observations(frame)).filter(event => event.type === 'click')).toMatchObject([
    {remaining_ms: 1, blocked: false, state: 'NEAR_CUTOFF'},
    {remaining_ms: 0, blocked: true, state: 'NEAR_CUTOFF', reason: 'EXPIRED'},
    {remaining_ms: -1, blocked: true, state: 'NEAR_CUTOFF', reason: 'EXPIRED'},
  ]);
});

test('blocks a press when a readiness wait crosses cutoff', async ({page}) => {
  const frame = await openFixture(page);
  await setClock(frame, deadline - margin - 1);
  expect(await frame.evaluate(() => window.cutoffTestReady)).toBe(false);
  const ready = frame.waitForFunction(() => window.cutoffTestReady);
  await setClock(frame, deadline + margin + 1);
  await frame.evaluate(() => dispatchEvent(new Event('test-ready')));
  await ready;
  await frame.locator('button').click();
  expect(await events(frame)).toEqual([]);
  expect(await observations(frame)).toEqual(expect.arrayContaining([
    expect.objectContaining({type: 'pointerdown', state: 'BLOCKED', reason: 'EXPIRED'}),
    expect.objectContaining({type: 'click', state: 'BLOCKED', reason: 'EXPIRED'}),
  ]));
});

test('blocks release after a trusted press inside the uncertainty margin', async ({page}) => {
  const frame = await openFixture(page);
  const button = await frame.locator('button').boundingBox();
  expect(button).not.toBeNull();
  await page.mouse.move(button!.x + button!.width / 2, button!.y + button!.height / 2);
  await setClock(frame, deadline - 1);
  await page.mouse.down();
  await setClock(frame, deadline);
  await page.mouse.up();
  expect(await events(frame)).toEqual(['window:pointerdown', 'window:mousedown']);
  expect(await observations(frame)).toEqual(expect.arrayContaining([
    expect.objectContaining({type: 'pointerdown', blocked: false, state: 'NEAR_CUTOFF'}),
    expect.objectContaining({type: 'pointerup', blocked: true, reason: 'EXPIRED'}),
    expect.objectContaining({type: 'mouseup', blocked: true, reason: 'EXPIRED'}),
  ]));
});

test('blocks keyboard, touch, alternate click and both form methods', async ({page}) => {
  const frame = await openFixture(page);
  const button = frame.getByRole('button', {name: 'Post'});
  await button.press('Enter');
  expect(await events(frame)).toContain('post');
  await frame.evaluate(() => { window.cutoffTestEvents.length = 0; });
  await setClock(frame, deadline);
  await button.press('Enter');
  await button.press('Space');
  const canceled = await frame.evaluate(() => {
    const form = document.querySelector('form')!;
    form.querySelector('input')!.value = '';
    form.requestSubmit();
    form.submit();
    const button = form.querySelector('button')!;
    return ['touchstart', 'touchend', 'auxclick', 'submit'].map(type =>
      !button.dispatchEvent(new Event(type, {bubbles: true, cancelable: true, composed: true})),
    );
  });
  expect(canceled).toEqual([true, true, true, true]);
  expect(await events(frame)).toEqual([]);
  const types = (await observations(frame)).filter(event => event.blocked).map(event => event.type);
  expect(types).toEqual(expect.arrayContaining([
    'keydown', 'keyup', 'touchstart', 'touchend', 'auxclick', 'submit', 'form.requestSubmit', 'form.submit',
  ]));
});

test('reads all frames and requires a new document identity on navigation', async ({page}) => {
  const frame = await openFixture(page);
  const before = await readHandshake(page, target, 1, digest);
  expect(before).toMatchObject({version: 1, deadline_sha256: digest, target});
  expect(before!.expected_frames).toHaveLength(3);
  expect(before!.armed_frames).toEqual(before!.expected_frames);
  const leaf = await frame.evaluate(() => window.__balootCutoffGuard.read().document_id);
  expect(before!.armed_frames).toContain(leaf);

  await frame.goto(`${leafUrl}?new-document`);
  const after = await readHandshake(page, target, 1, digest);
  expect(after!.armed_frames).toEqual(after!.expected_frames);
  expect(after!.armed_frames).toHaveLength(3);
  expect(after!.armed_frames).not.toContain(leaf);

  // A new document with a rolled-back wall clock still sees the expired renderer epoch.
  await frame.goto(`${leafUrl}?rolled-back`);
  const expired = await readHandshake(page, target, 1, digest);
  expect(expired!.expected_frames).toHaveLength(3);
  expect(expired!.armed_frames).toHaveLength(2);
  await frame.getByRole('button', {name: 'Post'}).click();
  expect(await events(frame)).toEqual([]);
});

test('holds for a missing nested guard or a mismatched seal or version', async ({page}) => {
  const frame = await openFixture(page, true);
  expect(await frame.evaluate(() => window.__balootCutoffGuard)).toBeUndefined();
  expect(await readHandshake(page, target, 1, digest)).toBeNull();
  await setClock(frame, deadline);
  await frame.getByRole('button', {name: 'Post'}).click();
  expect(await events(frame)).toContain('post');

  await frame.goto(`${leafUrl}?rearmed`);
  expect((await readHandshake(page, target, 1, digest))!.armed_frames).toHaveLength(3);
  expect((await readHandshake(page, target, 1, '0'.repeat(64)))!.armed_frames).toEqual([]);
  expect((await readHandshake(page, target, 2, digest))!.armed_frames).toEqual([]);
});

for (const [reason, wall, elapsed] of [
  ['CLOCK_DISCONTINUITY', anchor - 1, 1],
  ['CLOCK_DRIFT', anchor + 2001, 1000],
] as const) {
  test(`latches ${reason} before the deadline`, async ({page}) => {
    const frame = await openFixture(page);
    await setClock(frame, wall, elapsed);
    await frame.locator('button').click();
    await setClock(frame, anchor + 2100);
    await frame.locator('button').click();
    expect(await events(frame)).toEqual([]);
    expect((await observations(frame)).filter(event => event.type === 'click')).toMatchObject([
      {blocked: true, reason}, {blocked: true, reason},
    ]);
    expect((await readHandshake(page, target, 1, digest))!.armed_frames).toHaveLength(2);
  });
}
