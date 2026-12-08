import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {expect, test, type Frame, type Locator, type Page} from '@playwright/test';

const deadlineUtc = '2040-01-01T00:00:10Z';
const deadline = Date.parse(deadlineUtc);
const anchor = deadline - 60_000;
const digest = createHash('sha256').update(deadlineUtc, 'ascii').digest('hex');
const token = 'f'.repeat(64);
const topUrl = 'http://127.0.0.1/cutoff-fixture/top';
const leafUrl = 'http://127.0.0.1/cutoff-fixture/leaf';

type Target = {tab_id: string; document_id: string; target_id: string};
type GuardEvent = {type: string; state: string; reason: string | null; blocked: boolean; remaining_ms: number};
type Snapshot = {
  status: 'READY' | 'HOLD';
  version: number;
  deadline_sha256: string;
  admit_margin_ms: number;
  target: Target;
  expected_frames: string[];
  armed_frames: string[];
  expected_targets: string[];
  armed_targets: string[];
  post_frame_id: string | null;
  post_target_id: string | null;
  max_touch_points: number;
  touch_emulation: boolean;
};
type CutoffHost = {
  readCutoffHandshake(page: Page, options: {
    target: Target; postControl: Locator; version: number; deadline_sha256: string;
    admit_margin_ms: number; touch_emulation: boolean;
  }): Promise<Snapshot | null>;
  authorizeCutoffTarget(control: Locator, snapshot: Snapshot | null, token: string): Promise<boolean>;
  readCutoffOutcome(control: Locator, snapshot: Snapshot, receipt: {
    acknowledged: boolean; completion_utc_ms: number | null; observed_utc_ms: number;
  }): Promise<{state: string; reason: string; replay: boolean; hold_day: boolean; notify_master: boolean; events: GuardEvent[] | null}>;
};

declare global {
  interface Window {
    __balootCutoffGuard?: {
      read(): {document_id: string};
      observations(): GuardEvent[];
    };
    setCutoffTestClock(wall: number, elapsed: number): void;
    cutoffTestEvents: string[];
    cutoffTestReady: boolean;
    cutoffTestSlowListener: boolean;
    cutoffTestHandlerTime: number | null;
  }
}

const fixture = `<!doctype html>
  <form action="/cutoff-fixture/posted" method="post">
    <input name="required" required value="synthetic">
    <button>Post</button>
  </form>
  <script>
    window.cutoffTestEvents = [];
    window.cutoffTestSlowListener = false;
    window.cutoffTestHandlerTime = null;
    window.addEventListener('click', () => {
      if (cutoffTestSlowListener) setCutoffTestClock(${deadline}, ${deadline - anchor});
    }, {capture: true});
    for (const type of ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'touchstart', 'touchend',
                        'click', 'auxclick', 'keydown', 'keyup', 'submit', 'invalid']) {
      window.addEventListener(type, event => {
        cutoffTestEvents.push('window:' + type);
        if (type === 'submit') event.preventDefault();
      }, {capture: true});
    }
    document.querySelector('button').onclick = () => {
      cutoffTestEvents.push('post');
      window.cutoffTestHandlerTime = Date.now();
    };
    window.cutoffTestReady = false;
    addEventListener('test-ready', () => { window.cutoffTestReady = true; }, {once: true});
  </script>`;

let initScript: string;
let margin: number;
let host: CutoffHost;

test.describe.configure({timeout: 60_000, retries: 0});
test.use({launchOptions: {args: ['--site-per-process']}});

test.beforeAll(() => {
  const output = execFileSync('python', ['-P', '-c', `
import json
import sys
from baloot_platform.publishing.cutoff_guard import cutoff_handshake_script, guard_admit_margin_ms, render_cutoff_init_script
margin = guard_admit_margin_ms()
print(json.dumps([
    render_cutoff_init_script(sys.argv[1], uncertainty_ms=margin + 25, authorization_token=sys.argv[2]),
    cutoff_handshake_script(),
    margin,
]))
`, deadlineUtc, token], {encoding: 'utf8'});
  const [init, collector, admitMargin] = JSON.parse(output) as [string, string, number];
  initScript = init;
  host = new Function(`return ${collector}`)();
  margin = admitMargin;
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

async function snapshot(page: Page, frame: Frame, overrides: {
  version?: number; deadline_sha256?: string; admit_margin_ms?: number; touch_emulation?: boolean; document_id?: string;
} = {}) {
  const root = await page.context().newCDPSession(page);
  const {targetInfo} = await root.send('Target.getTargetInfo');
  await root.detach();
  const postControl = frame.getByRole('button', {name: 'Post'});
  const document = await frame.evaluate(() => window.__balootCutoffGuard?.read().document_id ?? 'missing');
  const {document_id = document, ...expected} = overrides;
  return host.readCutoffHandshake(page, {
    target: {tab_id: targetInfo.targetId, document_id, target_id: 'synthetic-post'},
    postControl, version: 1, deadline_sha256: digest, admit_margin_ms: margin, touch_emulation: false, ...expected,
  });
}

async function arm(page: Page, frame: Frame) {
  const current = await snapshot(page, frame);
  expect(current?.status).toBe('READY');
  expect(await host.authorizeCutoffTarget(frame.locator('button'), current, token)).toBe(true);
  return current!;
}

function setClock(frame: Frame, wall: number, elapsed = wall - anchor) {
  return frame.evaluate(([wall, elapsed]) => window.setCutoffTestClock(wall, elapsed), [wall, elapsed]);
}

function click(frame: Frame) {
  return frame.locator('button').evaluate((button: HTMLButtonElement) => button.click());
}

function events(frame: Frame) {
  return frame.evaluate(() => window.cutoffTestEvents);
}

function observations(frame: Frame) {
  return frame.evaluate(() => window.__balootCutoffGuard!.observations());
}

test('keeps pre-handshake input closed and blocks the margin and deadline ticks', async ({page}) => {
  const frame = await openFixture(page);
  await click(frame);
  expect(await events(frame)).toEqual([]);
  expect(await observations(frame)).toContainEqual(expect.objectContaining({type: 'click', reason: 'NOT_AUTHORIZED'}));
  const current = await snapshot(page, frame);
  expect(await host.authorizeCutoffTarget(frame.locator('button'), current, 'unbound')).toBe(false);
  await arm(page, frame);
  await setClock(frame, deadline - margin - 1);
  await click(frame);
  expect(await events(frame)).toEqual(['window:click', 'post', 'window:submit']);
  for (const time of [deadline - margin, deadline - 1, deadline, deadline + 1]) {
    await setClock(frame, time);
    await click(frame);
  }
  expect(await events(frame)).toEqual(['window:click', 'post', 'window:submit']);
  expect((await observations(frame)).filter(event => event.type === 'click' && event.state === 'NEAR_CUTOFF'))
    .toMatchObject([
      {remaining_ms: margin + 1, blocked: false},
      {remaining_ms: margin, blocked: true, reason: 'ADMISSION_MARGIN'},
      {remaining_ms: 1, blocked: true, reason: 'ADMISSION_MARGIN'},
      {remaining_ms: 0, blocked: true, reason: 'EXPIRED'},
      {remaining_ms: -1, blocked: true, reason: 'EXPIRED'},
    ]);
});

test('reconciles a queued press whose delivery crosses expiry and whose acknowledgement is lost', async ({page}) => {
  const frame = await openFixture(page);
  const current = await arm(page, frame);
  const ready = frame.waitForFunction(() => window.cutoffTestReady);
  let sends = 0;
  const queuedPress = ready.then(async () => {
    sends++;
    await frame.locator('button').click();
    throw new Error('synthetic acknowledgement lost');
  });
  const lost = expect(queuedPress).rejects.toThrow('synthetic acknowledgement lost');
  await setClock(frame, deadline);
  await frame.evaluate(() => dispatchEvent(new Event('test-ready')));
  await lost;
  expect(await events(frame)).toEqual([]);
  expect(await host.readCutoffOutcome(frame.locator('button'), current, {
    acknowledged: false, completion_utc_ms: null, observed_utc_ms: deadline,
  })).toMatchObject({
    state: 'UNKNOWN', replay: false, reason: 'LATE_POSSIBLE', hold_day: true, notify_master: true,
    events: expect.arrayContaining([expect.objectContaining({type: 'pointerdown', reason: 'EXPIRED'})]),
  });
  expect(sends).toBe(1);
});

test('blocks release after a trusted press near the admission margin', async ({page}) => {
  const frame = await openFixture(page);
  await arm(page, frame);
  const button = await frame.locator('button').boundingBox();
  expect(button).not.toBeNull();
  await page.mouse.move(button!.x + button!.width / 2, button!.y + button!.height / 2);
  await setClock(frame, deadline - margin - 1);
  await page.mouse.down();
  await setClock(frame, deadline - margin);
  await page.mouse.up();
  expect(await events(frame)).toEqual(['window:pointerdown', 'window:mousedown']);
  expect(await observations(frame)).toEqual(expect.arrayContaining([
    expect.objectContaining({type: 'pointerdown', blocked: false, state: 'NEAR_CUTOFF'}),
    expect.objectContaining({type: 'pointerup', blocked: true, reason: 'ADMISSION_MARGIN'}),
    expect.objectContaining({type: 'mouseup', blocked: true, reason: 'ADMISSION_MARGIN'}),
  ]));
});

test('blocks keyboard, synthetic touch, alternate click and both form methods', async ({page}) => {
  const frame = await openFixture(page);
  await arm(page, frame);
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
    const options = {bubbles: true, cancelable: true, composed: true};
    return [new TouchEvent('touchstart', options), new TouchEvent('touchend', options),
            new MouseEvent('auxclick', options), new SubmitEvent('submit', options)]
      .map(event => !button.dispatchEvent(event));
  });
  expect(canceled).toEqual([true, true, true, true]);
  expect(await events(frame)).toEqual([]);
  expect((await observations(frame)).filter(event => event.blocked).map(event => event.type)).toEqual(expect.arrayContaining([
    'keydown', 'keyup', 'touchstart', 'touchend', 'auxclick', 'submit', 'form.requestSubmit', 'form.submit',
  ]));
});

test('counts Chromium OOPIF targets, binds the Post frame and re-arms on navigation', async ({page}) => {
  const frame = await openFixture(page);
  const before = await arm(page, frame);
  expect(before).toMatchObject({
    version: 1, deadline_sha256: digest, admit_margin_ms: margin, max_touch_points: 0, touch_emulation: false,
  });
  expect(before.expected_frames).toHaveLength(3);
  expect(before.armed_frames).toEqual(before.expected_frames.sort());
  expect(before.expected_targets).toHaveLength(3);
  expect(before.armed_targets).toEqual(before.expected_targets);
  const cdp = await page.context().newCDPSession(frame);
  expect(before.post_target_id).toBe((await cdp.send('Target.getTargetInfo')).targetInfo.targetId);
  expect(before.post_frame_id).toBe((await cdp.send('Page.getFrameTree')).frameTree.frame.id);
  await cdp.detach();

  await frame.goto(`${leafUrl}?new-document`);
  expect(await host.authorizeCutoffTarget(frame.locator('button'), before, token)).toBe(false);
  const after = await arm(page, frame);
  expect(after.expected_frames).not.toEqual(before.expected_frames);
  expect(after.target.document_id).not.toBe(before.target.document_id);

  await frame.goto(`${leafUrl}?rolled-back`);
  const expired = await snapshot(page, frame);
  expect(expired).toMatchObject({status: 'HOLD'});
  expect(expired!.expected_targets).toHaveLength(3);
  expect(expired!.armed_targets).toHaveLength(2);
  await click(frame);
  expect(await events(frame)).toEqual([]);
});

test('holds with zero host presses for an unarmed OOPIF or mismatched handshake', async ({page}) => {
  const frame = await openFixture(page, true);
  let presses = 0;
  const tryPress = async (current: Snapshot | null) => {
    if (await host.authorizeCutoffTarget(frame.locator('button'), current, token)) {
      presses++;
      await click(frame);
    }
  };
  const missing = await snapshot(page, frame);
  expect(missing).toMatchObject({status: 'HOLD', post_frame_id: null});
  expect(missing!.expected_targets).toHaveLength(3);
  expect(missing!.armed_targets).toHaveLength(2);
  await tryPress(missing);
  expect(await events(frame)).toEqual([]);
  await setClock(frame, deadline);
  await click(frame);
  expect(await events(frame)).toContain('post');

  await frame.goto(`${leafUrl}?rearmed`);
  const listFrames = page.frames.bind(page);
  try {
    page.frames = () => listFrames().filter(candidate => candidate !== frame);
    const unseen = await snapshot(page, frame);
    expect(unseen).toMatchObject({status: 'HOLD'});
    expect(unseen!.expected_targets).toHaveLength(3);
    expect(unseen!.armed_targets).toHaveLength(2);
    await tryPress(unseen);
  } finally {
    page.frames = listFrames;
  }
  for (const mismatch of [
    {deadline_sha256: '0'.repeat(64)}, {version: 2}, {admit_margin_ms: margin + 1}, {document_id: '0'.repeat(32)},
  ]) {
    const current = await snapshot(page, frame, mismatch);
    expect(current?.status).toBe('HOLD');
    await tryPress(current);
  }
  expect(presses).toBe(0);
  expect(await events(frame)).toEqual([]);
});

test('allows desktop only and holds independently for capability or configured emulation', async ({page, browser}) => {
  const frame = await openFixture(page);
  expect(await snapshot(page, frame)).toMatchObject({status: 'READY', max_touch_points: 0, touch_emulation: false});
  const emulated = await snapshot(page, frame, {touch_emulation: true});
  expect(emulated).toMatchObject({status: 'HOLD', max_touch_points: 0, touch_emulation: true});
  expect(await host.authorizeCutoffTarget(frame.locator('button'), emulated, token)).toBe(false);

  const context = await browser.newContext({hasTouch: true});
  try {
    const touchPage = await context.newPage();
    const touchFrame = await openFixture(touchPage);
    const capable = await snapshot(touchPage, touchFrame);
    expect(capable).toMatchObject({status: 'HOLD', touch_emulation: false});
    expect(capable!.max_touch_points).toBeGreaterThan(0);
    expect(await host.authorizeCutoffTarget(touchFrame.locator('button'), capable, token)).toBe(false);
    await click(touchFrame);
    expect(await events(touchFrame)).toEqual([]);
  } finally {
    await context.close();
  }
});

test('refuses at the margin and holds the day if an earlier listener delays admitted activation', async ({page}) => {
  const frame = await openFixture(page);
  const current = await arm(page, frame);
  await frame.evaluate(() => { window.cutoffTestSlowListener = true; });
  await setClock(frame, deadline - margin - 1);
  await click(frame);
  const completion = await frame.evaluate(() => window.cutoffTestHandlerTime);
  expect(completion).toBe(deadline);
  // The guard re-checks at submit, even though the earlier click already passed its listener.
  expect(await events(frame)).toEqual(['window:click', 'post']);
  expect(await host.readCutoffOutcome(frame.locator('button'), current, {
    acknowledged: true, completion_utc_ms: completion, observed_utc_ms: deadline,
  })).toMatchObject({state: 'UNKNOWN', reason: 'LATE_POSSIBLE', replay: false, hold_day: true, notify_master: true});

  await frame.goto(`${leafUrl}?fresh-margin`);
  await arm(page, frame);
  await frame.evaluate(() => { window.cutoffTestSlowListener = true; });
  await setClock(frame, deadline - margin);
  await click(frame);
  expect(await events(frame)).toEqual([]);
  expect(await frame.evaluate(() => window.cutoffTestHandlerTime)).toBeNull();
});

for (const [reason, wall, elapsed] of [
  ['CLOCK_DISCONTINUITY', anchor - 1, 1],
  ['CLOCK_DISCONTINUITY', anchor + 1500, 2000],
  ['CLOCK_DRIFT', anchor + 2001, 1000],
] as const) {
  test(`latches ${reason} at wall offset ${wall - anchor} ms`, async ({page}) => {
    const frame = await openFixture(page);
    await arm(page, frame);
    await setClock(frame, wall, elapsed);
    await click(frame);
    await setClock(frame, anchor + 2100);
    await click(frame);
    expect(await events(frame)).toEqual([]);
    expect((await observations(frame)).filter(event => event.type === 'click')).toMatchObject([
      {blocked: true, reason}, {blocked: true, reason},
    ]);
    const current = await snapshot(page, frame);
    expect(current?.status).toBe('HOLD');
    expect(current!.armed_targets).toHaveLength(2);
  });
}
