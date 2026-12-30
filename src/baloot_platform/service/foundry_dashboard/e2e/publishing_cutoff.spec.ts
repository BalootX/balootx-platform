import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {readFileSync, readdirSync} from 'node:fs';
import {mkdir, writeFile} from 'node:fs/promises';
import {dirname} from 'node:path';
import {fileURLToPath} from 'node:url';
import {MessageChannel} from 'node:worker_threads';
import {expect, test, type Frame, type Locator, type Page} from '@playwright/test';

const deadlineUtc = '2040-01-01T00:00:10Z';
const deadline = Date.parse(deadlineUtc);
const anchor = deadline - 60_000;
const digest = createHash('sha256').update(deadlineUtc, 'ascii').digest('hex');
const token = 'f'.repeat(64);
const topUrl = 'http://127.0.0.1/cutoff-fixture/top';
const leafUrl = 'http://127.0.0.1/cutoff-fixture/leaf';
const checkedInGuard = new URL('../../../publishing/cutoff_guard.js', import.meta.url);

type Target = {tab_id: string; document_id: string; target_id: string};
type GuardEvent = {type: string; state: string; reason: string | null; blocked: boolean; remaining_ms: number; phase?: string};
type Snapshot = {
  status: 'READY' | 'HOLD';
  reason: string | null;
  version: number;
  deadline_sha256: string;
  deadline_ms: number | null;
  admit_margin_ms: number;
  target: Target;
  expected_frames: string[];
  armed_frames: string[];
  expected_targets: string[];
  armed_targets: string[];
  post_frame_id: string | null;
  post_target_id: string | null;
  post_control_id: string | null;
  max_touch_points: number;
  touch_emulation: boolean;
};

const sharedFixtures = new URL('../../../../../tests/fixtures/publishing_cutoff_handshake/', import.meta.url);

function normalizeHandshake(current: Snapshot): Snapshot {
  // Alias Chromium-generated IDs while preserving the independently compared frame and target relationships.
  const frameIds = new Map(current.expected_frames.filter(key => !key.startsWith(`${current.post_frame_id}/`))
    .map((key, index) => [key, `frame-${index + 1}/loader`]));
  for (const key of current.expected_frames) {
    if (key.startsWith(`${current.post_frame_id}/`)) frameIds.set(key, 'post-frame/loader');
  }
  const targetIds = new Map([
    [current.target.tab_id, 'top-target'], [current.post_target_id, 'post-target'],
  ]);
  for (const target of current.expected_targets) {
    if (!targetIds.has(target)) targetIds.set(target, 'embedded-target');
  }
  return {
    ...current,
    expected_frames: current.expected_frames.map(key => frameIds.get(key)!).sort(),
    armed_frames: current.armed_frames.map(key => frameIds.get(key)!).sort(),
    expected_targets: current.expected_targets.map(key => targetIds.get(key)!).sort(),
    armed_targets: current.armed_targets.map(key => targetIds.get(key)!).sort(),
    post_frame_id: current.post_frame_id && 'post-frame',
    post_target_id: current.post_target_id && 'post-target',
    post_control_id: current.post_control_id && 'post-control',
    target: {
      tab_id: targetIds.get(current.target.tab_id)!, document_id: current.target.document_id && 'post-document',
      target_id: current.target.target_id === current.post_control_id ? 'post-control' : 'stale-control',
    },
  };
}

async function recordHandshakeFixture(filename: string, emitted: Record<string, unknown>) {
  const expectedBytes = readFileSync(new URL(filename, sharedFixtures), 'utf8');
  const expected = JSON.parse(expectedBytes);
  expect(emitted, filename).toStrictEqual(expected);

  // Order keys by the shared encoding after checking that the emitter supplied exactly that shape.
  const ordered = Object.fromEntries(Object.keys(expected).map(key => [key, emitted[key]]));
  const bytes = `${JSON.stringify(ordered, null, 2)}\n`;
  expect(bytes, filename).toBe(expectedBytes);
  const output = test.info().outputPath('publishing-cutoff-handshake', filename);
  await mkdir(dirname(output), {recursive: true});
  await writeFile(output, bytes);
}

function fixtureWire(snapshot: Snapshot, filename: string): Snapshot {
  const valid = JSON.parse(readFileSync(new URL('valid.json', sharedFixtures), 'utf8'));
  const invalid = JSON.parse(readFileSync(new URL(filename, sharedFixtures), 'utf8'));
  const dirty: Record<string, unknown> = {...snapshot};
  for (const key of Object.keys(valid)) {
    if (!Object.hasOwn(invalid, key)) delete dirty[key];
  }
  for (const [key, value] of Object.entries(invalid)) {
    if (JSON.stringify(value) === JSON.stringify(valid[key])) continue;
    if (key === 'target') {
      dirty.target = {...snapshot.target, target_id: invalid.target.target_id};
    } else if (key === 'armed_frames' || key === 'armed_targets') {
      dirty[key] = snapshot[key].slice(0, invalid[key].length);
    } else {
      dirty[key] = value;
    }
  }
  return dirty as Snapshot;
}

function expectSharedHandshake(current: Snapshot, filename: string) {
  return recordHandshakeFixture(filename, normalizeHandshake(current));
}
type DispatchReceipt = {acknowledged: boolean; completion_utc_ms?: number | null; network_submit_utc_ms?: number; observed_utc_ms: number};
type CutoffOutcome = {state: string; reason: string; replay: boolean; hold_day: boolean; notify_master: boolean; events: GuardEvent[] | null};
type CutoffHost = {
  readCutoffHandshake(page: Page, options: {
    target: Target; postControl: Locator; version: number; deadline_sha256: string;
    admit_margin_ms: number; touch_emulation: boolean;
  }): Promise<Snapshot | null>;
  authorizeCutoffTarget(control: Locator, snapshot: Snapshot | null, token: string): Promise<boolean>;
  readCutoffOutcome(control: Locator, snapshot: Snapshot, receipt: DispatchReceipt): Promise<CutoffOutcome>;
  observeCutoffDispatch(control: Locator, snapshot: Snapshot, enqueueOnce: () => Promise<boolean>,
    readOnlyReceipt: () => Promise<Omit<DispatchReceipt, 'acknowledged'>>): Promise<CutoffOutcome>;
};

declare global {
  interface Window {
    __balootCutoffGuard?: {
      read(): {version: number; deadline_sha256: string; armed: boolean; document_id: string};
      identify(control: Element): {document_id: string; control_id: string} | null;
      observations(): GuardEvent[];
      completion(): {document_id: string; pending: number; events: GuardEvent[]};
    };
    setCutoffTestClock(wall: number, elapsed: number): void;
    startCutoffTestClock(wall: number): number;
    stallCutoffTestUntil(wall: number): void;
    realCutoffTestTime(): number;
    lastCutoffClockSample(): number | null;
    announceCutoffTransportReady(deadline: number): Promise<void>;
    cutoffTestEvents: string[];
    cutoffTestSendForm: boolean;
    cutoffTestDispatchSamples: number[];
    cutoffTestSlowListener: boolean;
    cutoffTestHandlerTime: number | null;
  }
}

const fixture = `<!doctype html>
  <form action="/cutoff-fixture/posted" method="post">
    <input name="required" required value="synthetic">
    <button>Post</button><button type="button">Other</button>
  </form>
  <script>
    window.cutoffTestEvents = [];
    window.cutoffTestSendForm = false;
    window.cutoffTestDispatchSamples = [];
    window.cutoffTestSlowListener = false;
    window.cutoffTestHandlerTime = null;
    let admittedAt = null;
    window.addEventListener('click', () => {
      // This first fixture listener runs immediately after the guard's capture check.
      admittedAt = lastCutoffClockSample();
      if (cutoffTestSlowListener) {
        // Deliberately occupy the renderer across the seal while the real clock advances.
        stallCutoffTestUntil(${deadline});
      }
    }, {capture: true});
    for (const type of ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'touchstart', 'touchend',
                        'click', 'auxclick', 'keydown', 'keyup', 'submit', 'invalid']) {
      window.addEventListener(type, event => {
        cutoffTestEvents.push('window:' + type);
        if (type === 'submit' && !cutoffTestSendForm) event.preventDefault();
      }, {capture: true});
    }
    document.querySelector('button').onclick = () => {
      cutoffTestEvents.push('post');
      window.cutoffTestHandlerTime = Date.now();
      const start = admittedAt;
      admittedAt = null;
      if (start !== null) cutoffTestDispatchSamples.push(realCutoffTestTime() - start);
    };
    document.querySelector('button[type="button"]').onclick = () => cutoffTestEvents.push('other');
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
  expect(init).toContain(readFileSync(checkedInGuard, 'utf8'));
  initScript = init;
  host = new Function(`return ${collector}`)();
  margin = admitMargin;
});

async function openFixture(page: Page, missingGuard = false, injectedScript = initScript, deferCompletion = false) {
  await page.route('**/cutoff-fixture/**', async route => {
    const path = new URL(route.request().url()).pathname;
    const body = path.endsWith('/top')
      ? '<iframe src="http://localhost/cutoff-fixture/middle" width="400" height="300"></iframe>'
      : path.endsWith('/middle') ? `<iframe src="${leafUrl}"></iframe>` : fixture;
    await route.fulfill({contentType: 'text/html', body});
  });
  await page.addInitScript({content: `
    (() => {
    const originalTimeout = window.setTimeout;
    if (${deferCompletion}) window.setTimeout = () => 0;
    (() => {
      const realNow = performance.now.bind(performance);
      const realWall = Date.now.bind(Date);
      let wall = ${anchor};
      let elapsed = location.search === '?rolled-back' ? ${deadline - anchor} : 0;
      let started = null;
      let lastSample = null;
      const advance = (now = realNow()) => started === null ? 0 : now - started;
      Date.now = () => wall + Math.floor(advance());
      Object.defineProperties(performance, {
        timeOrigin: {value: ${anchor}},
        now: {value: () => {
          lastSample = realNow();
          return elapsed + advance(lastSample);
        }},
      });
      window.lastCutoffClockSample = () => lastSample;
      window.setCutoffTestClock = (nextWall, nextElapsed) => { wall = nextWall; elapsed = nextElapsed; started = null; };
      window.startCutoffTestClock = nextWall => {
        wall = nextWall;
        elapsed = wall - ${anchor};
        started = realNow();
        return realWall() + ${deadline} - wall;
      };
      window.stallCutoffTestUntil = endWall => {
        if (started === null) throw new Error('Synthetic live clock is stopped');
        const end = started + endWall - wall;
        while (realNow() < end) {}
      };
      window.realCutoffTestTime = realNow;
    })();
    if (!(${missingGuard} && location.pathname.endsWith('/leaf') && !location.search)) {
      ${injectedScript}
    }
    window.setTimeout = originalTimeout;
    })();
  `});
  await page.goto(topUrl);
  expect(page.frames()).toHaveLength(3);
  return page.frames().find(frame => frame.url() === leafUrl)!;
}

async function snapshot(page: Page, frame: Frame, overrides: {
  version?: number; deadline_sha256?: string; admit_margin_ms?: number; touch_emulation?: boolean;
  document_id?: string; target_id?: string;
} = {}, afterReadPostControl?: () => Promise<void>) {
  const root = await page.context().newCDPSession(page);
  const {targetInfo} = await root.send('Target.getTargetInfo');
  await root.detach();
  const postControl = postButton(frame);
  const control = await postControl.evaluate(node => window.__balootCutoffGuard?.identify(node));
  if (afterReadPostControl) {
    const evaluate = postControl.evaluate.bind(postControl);
    postControl.evaluate = new Proxy(evaluate, {
      apply: async (method, _receiver, args) => {
        const result = await Reflect.apply(method, postControl, args);
        await afterReadPostControl();
        return result;
      },
    });
  }
  const {document_id = control?.document_id ?? 'missing', target_id = control?.control_id ?? 'missing', ...expected} = overrides;
  return host.readCutoffHandshake(page, {
    target: {tab_id: targetInfo.targetId, document_id, target_id},
    postControl, version: 1, deadline_sha256: digest, admit_margin_ms: margin, touch_emulation: false, ...expected,
  });
}

async function arm(page: Page, frame: Frame) {
  const current = await snapshot(page, frame);
  expect(current?.status).toBe('READY');
  expect(await host.authorizeCutoffTarget(postButton(frame), current, token)).toBe(true);
  return current!;
}

function setClock(frame: Frame, wall: number, elapsed = wall - anchor) {
  return frame.evaluate(([wall, elapsed]) => window.setCutoffTestClock(wall, elapsed), [wall, elapsed]);
}

function postButton(frame: Frame) {
  return frame.getByRole('button', {name: 'Post'});
}

function click(frame: Frame) {
  return postButton(frame).click();
}

function events(frame: Frame) {
  return frame.evaluate(() => window.cutoffTestEvents);
}

function observations(frame: Frame) {
  return frame.evaluate(() => window.__balootCutoffGuard!.observations());
}

const sinkUrl = new URL('/cutoff-fixture/posted', leafUrl).href;

async function openSubmissionSink(page: Page, frame: Frame) {
  const submissions: string[] = [];
  await page.route(sinkUrl, async route => {
    const request = route.request();
    submissions.push(request.method());
    // An actual browser request with an empty response keeps the approved document in place.
    await route.fulfill({status: 204});
  });
  await frame.evaluate(() => { window.cutoffTestSendForm = true; });
  return submissions;
}

function waitForSubmission(page: Page) {
  return page.waitForResponse(response => response.url() === sinkUrl && response.request().method() === 'POST');
}

test('arms the checked-in guard bytes before the first input', async ({page}) => {
  const url = 'http://127.0.0.1/cutoff-fixture/shipped';
  const asset = new URL('guard.js', url).href;
  const config = {
    deadline_ms: deadline, deadline_sha256: digest, uncertainty_ms: margin + 25,
    admit_margin_ms: margin, authorization_token: token,
  };
  await page.route(asset, route => route.fulfill({path: fileURLToPath(checkedInGuard), contentType: 'text/javascript'}));
  await page.route(url, route => route.fulfill({contentType: 'text/html', body: `<!doctype html>
    <script src="guard.js"></script>
    <script>installCutoffGuard(${JSON.stringify(config)});</script>
    <button type="button" onclick="this.dataset.activated = 'yes'">Post</button>`}));

  const loaded = page.waitForResponse(asset);
  await page.goto(url);
  expect(await (await loaded).body()).toEqual(readFileSync(checkedInGuard));
  expect(await page.evaluate(() => window.__balootCutoffGuard?.read())).toMatchObject({
    version: 1, deadline_sha256: digest, armed: true,
  });
  expect(await observations(page.mainFrame())).toEqual([]);

  const button = postButton(page.mainFrame());
  const box = await button.boundingBox();
  expect(box).not.toBeNull();
  await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
  expect(await observations(page.mainFrame())).toEqual([]);
  await button.click();
  expect(await button.getAttribute('data-activated')).toBeNull();
  expect(await observations(page.mainFrame())).toContainEqual(expect.objectContaining({
    type: 'click', blocked: true, reason: 'NOT_AUTHORIZED',
  }));
});

test('keeps repeated real-clock samples healthy while clock faults fail closed', async ({page}) => {
  await page.goto('about:blank');
  await page.addScriptTag({path: fileURLToPath(checkedInGuard)});
  const result = await page.evaluate(({deadline_ms, deadline_sha256, uncertainty_ms, admit_margin_ms, authorization_token}) => {
    const install = (window as unknown as {installCutoffGuard: (config: Record<string, unknown>) => void}).installCutoffGuard;
    install({deadline_ms, deadline_sha256, uncertainty_ms, admit_margin_ms, authorization_token});
    const samples = Array.from({length: 5000}, () => window.__balootCutoffGuard!.read());
    return {armed: samples.every(sample => sample.armed), observations: window.__balootCutoffGuard!.observations()};
  }, {
    deadline_ms: Date.now() + 60_000, deadline_sha256: digest, uncertainty_ms: margin + 25,
    admit_margin_ms: margin, authorization_token: token,
  });
  expect(result.armed).toBe(true);
  expect(result.observations).toEqual([]);
  // The synthetic rollback and stalled-clock cases below remain fail-closed regressions.
});

test('keeps pre-handshake input closed and blocks the margin and deadline ticks', async ({page}) => {
  const frame = await openFixture(page);
  await click(frame);
  expect(await events(frame)).toEqual([]);
  expect(await observations(frame)).toContainEqual(expect.objectContaining({type: 'click', reason: 'NOT_AUTHORIZED'}));
  const current = await snapshot(page, frame);
  expect(await host.authorizeCutoffTarget(postButton(frame), current, 'unbound')).toBe(false);
  await arm(page, frame);
  await setClock(frame, deadline - margin - 1);
  await click(frame);
  expect(await events(frame)).toEqual([
    'window:pointerdown', 'window:mousedown', 'window:pointerup', 'window:mouseup',
    'window:click', 'post', 'window:submit',
  ]);
  for (const time of [deadline - margin, deadline - 1, deadline, deadline + 1]) {
    await setClock(frame, time);
    await click(frame);
  }
  expect(await events(frame)).toEqual([
    'window:pointerdown', 'window:mousedown', 'window:pointerup', 'window:mouseup',
    'window:click', 'post', 'window:submit',
  ]);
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
  const rect = await postButton(frame).boundingBox();
  expect(rect).not.toBeNull();
  const cdp = await page.context().newCDPSession(page);
  let signalReady!: (deadline: number) => void;
  const rendererReady = new Promise<number>(resolve => { signalReady = resolve; });
  await page.exposeFunction('announceCutoffTransportReady', (realDeadline: number) => signalReady(realDeadline));
  const busyRenderer = frame.evaluate(({deadline, margin}) => {
    const realDeadline = window.startCutoffTestClock(deadline - margin - 450);
    void window.announceCutoffTransportReady(realDeadline);
    window.stallCutoffTestUntil(deadline + 25);
  }, {deadline, margin});
  const realDeadline = await rendererReady;
  let enqueued = 0;
  const outcome = await host.observeCutoffDispatch(postButton(frame), current, () => {
    const {port1: senderReceipt, port2: browserReceipt} = new MessageChannel();
    const acknowledgement = new Promise<boolean>((resolve, reject) => {
      senderReceipt.once('message', resolve);
      senderReceipt.once('close', () => reject(new Error('Acknowledgement channel closed')));
    });
    enqueued = Date.now();
    void cdp.send('Input.dispatchMouseEvent', {
      type: 'mousePressed', button: 'left', clickCount: 1, buttons: 1,
      x: rect!.x + rect!.width / 2, y: rect!.y + rect!.height / 2, timestamp: enqueued / 1000,
    }).then(() => browserReceipt.postMessage(true)).catch(() => browserReceipt.close());
    senderReceipt.close();
    browserReceipt.close();
    return acknowledgement;
  }, async () => {
    await busyRenderer;
    await frame.waitForFunction(() => window.__balootCutoffGuard?.observations().some(event => event.type === 'pointerdown'));
    return {observed_utc_ms: deadline - 1};
  });
  await cdp.detach();
  expect(enqueued).toBeLessThan(realDeadline - margin);
  expect(await events(frame)).toEqual([]);
  expect(outcome).toMatchObject({
    state: 'UNKNOWN', replay: false, reason: 'NEAR_CUTOFF', hold_day: false, notify_master: false,
    events: expect.arrayContaining([expect.objectContaining({type: 'pointerdown', reason: 'EXPIRED'})]),
  });
  expect((await observations(frame)).filter(event => event.type === 'pointerdown')).toHaveLength(1);
});

test('blocks release after a trusted press near the admission margin', async ({page}) => {
  const frame = await openFixture(page);
  await arm(page, frame);
  const button = await postButton(frame).boundingBox();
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

test('refuses a page-scripted click after authorization', async ({page}) => {
  const frame = await openFixture(page);
  await arm(page, frame);
  await frame.evaluate(() => {
    (document.querySelector('button') as HTMLButtonElement).click();
  });
  expect(await events(frame)).toEqual([]);
  expect(await observations(frame)).toContainEqual(expect.objectContaining({
    type: 'click', blocked: true, reason: 'NOT_AUTHORIZED',
  }));
});

test('counts Chromium OOPIF targets, binds the Post frame and re-arms on navigation', async ({page}) => {
  const frame = await openFixture(page);
  const before = await arm(page, frame);
  await expectSharedHandshake(before, 'valid.json');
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
  expect(await host.authorizeCutoffTarget(postButton(frame), before, token)).toBe(false);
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

test('collects the topology-change refusal during live Post identity readback', async ({page}) => {
  const frame = await openFixture(page);
  const current = await snapshot(page, frame, {}, async () => {
    const attached = page.waitForEvent('frameattached');
    await page.evaluate(() => document.body.append(document.createElement('iframe')));
    await attached;
  });
  expect(current).toMatchObject({status: 'HOLD', reason: 'FRAME_TOPOLOGY_CHANGED'});
  await expectSharedHandshake(current!, 'invalid/frame-topology-changed.json');
  expect(await host.authorizeCutoffTarget(postButton(frame), current, token)).toBe(false);
});

test('holds with zero host presses for an unarmed OOPIF or mismatched handshake', async ({page}) => {
  const frame = await openFixture(page, true);
  let presses = 0;
  const tryPress = async (current: Snapshot | null) => {
    if (await host.authorizeCutoffTarget(postButton(frame), current, token)) {
      presses++;
      await click(frame);
    }
  };
  const missing = await snapshot(page, frame);
  expect(missing).toMatchObject({status: 'HOLD', reason: 'INCOMPLETE_GUARD', post_frame_id: null});
  expect(missing!.armed_frames).toHaveLength(2);
  expect(missing!.expected_targets).toHaveLength(3);
  expect(missing!.armed_targets).toHaveLength(2);
  await tryPress(missing);
  expect(await events(frame)).toEqual([]);
  await setClock(frame, deadline);
  await click(frame);
  expect(await events(frame)).toContain('post');

  await frame.goto(`${leafUrl}?rearmed`);
  const baseline = await snapshot(page, frame);
  expect(baseline?.status).toBe('READY');
  const ready = normalizeHandshake(baseline!);
  // Vary each census field independently after observing the corresponding real refusal.
  await recordHandshakeFixture('invalid/frames-unarmed.json', {
    ...ready, status: missing!.status, reason: missing!.reason,
    armed_frames: ready.armed_frames.filter(key => !key.startsWith(`${ready.post_frame_id}/`)),
  });

  const listFrames = page.frames.bind(page);
  try {
    page.frames = () => listFrames().filter(candidate => candidate !== frame);
    const unseen = await snapshot(page, frame);
    expect(unseen).toMatchObject({status: 'HOLD', reason: 'INCOMPLETE_GUARD'});
    expect(unseen!.expected_targets).toHaveLength(3);
    expect(unseen!.armed_targets).toHaveLength(2);
    await recordHandshakeFixture('invalid/targets-unarmed.json', {
      ...ready, status: unseen!.status, reason: unseen!.reason,
      armed_targets: ready.armed_targets.filter(key => key !== ready.post_target_id),
    });
    await tryPress(unseen);
  } finally {
    page.frames = listFrames;
  }
  // Derive deliberately malformed wire objects from the collector's actual READY reply.
  const {deadline_ms: deadlineMs, ...missingField} = ready;
  expect(deadlineMs).toBe(deadline);
  await recordHandshakeFixture('invalid/missing-field.json', missingField);
  await recordHandshakeFixture('invalid/unknown-field.json', {...ready, unexpected: true});
  await recordHandshakeFixture('invalid/wrong-deadline-digest.json', {...ready, deadline_sha256: '0'.repeat(64)});
  for (const mismatch of [
    {deadline_sha256: '0'.repeat(64)}, {version: 2}, {admit_margin_ms: 0}, {admit_margin_ms: 30_001},
    {admit_margin_ms: margin + 1}, {document_id: '0'.repeat(32)}, {target_id: '0'.repeat(32)},
  ]) {
    const current = await snapshot(page, frame, mismatch);
    expect(current?.status).toBe('HOLD');
    await tryPress(current);
  }
  expect(presses).toBe(0);
  expect(await events(frame)).toEqual([]);
});

test('checks all shared invalid wire fixtures at authorization', async ({page}) => {
  const frame = await openFixture(page);
  const current = await snapshot(page, frame);
  expect(current?.status).toBe('READY');
  const invalidDirectory = new URL('invalid/', sharedFixtures);
  const cases = readdirSync(invalidDirectory).filter(name => name.endsWith('.json')).sort();
  expect(cases).toContain('missing-field.json');
  expect(cases).toContain('unknown-field.json');
  for (const name of cases) {
    const wire = fixtureWire(current!, `invalid/${name}`);
    expect(await host.authorizeCutoffTarget(postButton(frame), wire, token), name).toBe(false);
    if (name.includes('unarmed') || name.startsWith('margin-')) {
      expect(await host.authorizeCutoffTarget(postButton(frame), {...wire, status: 'READY', reason: null}, token), name)
        .toBe(false);
    }
  }
  expect(await host.authorizeCutoffTarget(postButton(frame), {...current!, admit_margin_ms: margin + 1}, token)).toBe(false);
  expect(await host.authorizeCutoffTarget(postButton(frame), current, token)).toBe(true);
});

test('allows desktop only and holds independently for capability or configured emulation', async ({page, browser}) => {
  const frame = await openFixture(page);
  expect(await snapshot(page, frame)).toMatchObject({status: 'READY', max_touch_points: 0, touch_emulation: false});
  const emulated = await snapshot(page, frame, {touch_emulation: true});
  expect(emulated).toMatchObject({status: 'HOLD', max_touch_points: 0, touch_emulation: true});
  await expectSharedHandshake(emulated!, 'invalid/touch-emulated.json');
  expect(await host.authorizeCutoffTarget(postButton(frame), emulated, token)).toBe(false);

  const context = await browser.newContext({hasTouch: true});
  try {
    const touchPage = await context.newPage();
    const touchFrame = await openFixture(touchPage);
    const capable = await snapshot(touchPage, touchFrame);
    expect(capable).toMatchObject({status: 'HOLD', touch_emulation: false});
    expect(capable!.max_touch_points).toBeGreaterThan(0);
    await expectSharedHandshake(capable!, 'invalid/touch-capable.json');
    expect(await host.authorizeCutoffTarget(postButton(touchFrame), capable, token)).toBe(false);
    await click(touchFrame);
    expect(await events(touchFrame)).toEqual([]);
  } finally {
    await context.close();
  }
});

test('rechecks Chromium touch emulation when input reaches an armed document', async ({page}) => {
  const frame = await openFixture(page);
  await arm(page, frame);
  const cdp = await page.context().newCDPSession(frame);
  try {
    await cdp.send('Emulation.setTouchEmulationEnabled', {enabled: true, maxTouchPoints: 2});
    expect(await frame.evaluate(() => navigator.maxTouchPoints)).toBe(2);
    await click(frame);
    expect(await events(frame)).toEqual([]);
    expect(await observations(frame)).toContainEqual(expect.objectContaining({
      type: 'click', blocked: true, reason: 'TOUCH_SESSION',
    }));
  } finally {
    await cdp.detach();
  }
});

test('rejects trusted touch delivery to an armed desktop Post control', async ({page}) => {
  const frame = await openFixture(page);
  await arm(page, frame);
  const box = await postButton(frame).boundingBox();
  expect(box).not.toBeNull();
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchStart', touchPoints: [{x: box!.x + box!.width / 2, y: box!.y + box!.height / 2}],
    });
    await cdp.send('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []});
    expect(await events(frame)).toEqual([]);
    expect((await observations(frame)).some(event => event.reason === 'TOUCH_SESSION' && event.blocked)).toBe(true);
  } finally {
    await cdp.detach();
  }
});

for (const invalid of [0, 30_001]) {
  test(`holds when the host and renderer both claim an invalid ${invalid} ms margin`, async ({page}) => {
    const script = initScript.replace(/"admit_margin_ms": \d+/, `"admit_margin_ms": ${invalid}`);
    expect(script).not.toBe(initScript);
    const frame = await openFixture(page, false, script);
    const current = await snapshot(page, frame, {admit_margin_ms: invalid});
    expect(current).toMatchObject({status: 'HOLD', reason: 'ADMISSION_POLICY_MISMATCH'});
    await expectSharedHandshake(current!, invalid === 0 ? 'invalid/margin-zero.json' : 'invalid/margin-over-cap.json');
    expect(await host.authorizeCutoffTarget(postButton(frame), current, token)).toBe(false);
  });
}

test('rejects another Post control in the same document', async ({page}) => {
  const frame = await openFixture(page);
  const current = await snapshot(page, frame);
  expect(current?.status).toBe('READY');
  const other = frame.getByRole('button', {name: 'Other'});
  expect(await host.authorizeCutoffTarget(other, current, token)).toBe(false);
  await postButton(frame).evaluate((node: HTMLButtonElement) => {
    const replacement = node.cloneNode(true) as HTMLButtonElement;
    replacement.onclick = node.onclick;
    node.replaceWith(replacement);
  });
  expect(await host.authorizeCutoffTarget(postButton(frame), current, token)).toBe(false);
  const stale = await snapshot(page, frame, {target_id: current!.target.target_id});
  await expectSharedHandshake(stale!, 'invalid/stale-control.json');
  const fresh = await arm(page, frame);
  expect(fresh.target.document_id).toBe(current!.target.document_id);
  expect(fresh.post_control_id).not.toBe(current!.post_control_id);
  await other.evaluate((node: HTMLButtonElement) => node.click());
  expect(await events(frame)).toEqual([]);
  await click(frame);
  expect(await events(frame)).toEqual([
    'window:pointerdown', 'window:mousedown', 'window:pointerup', 'window:mouseup',
    'window:click', 'post', 'window:submit',
  ]);
});

for (const method of ['requestSubmit', 'submit'] as const) {
  test(`requires Post activation for form.${method}()`, async ({page}) => {
    const frame = await openFixture(page);
    await arm(page, frame);
    const submissions = await openSubmissionSink(page, frame);
    await frame.locator('form').evaluate((form: HTMLFormElement, method) => form[method](), method);
    expect(await observations(frame)).toContainEqual(expect.objectContaining({
      type: `form.${method}`, blocked: true, reason: 'NOT_AUTHORIZED',
    }));
    expect(submissions).toEqual([]);

    const button = postButton(frame);
    await button.evaluate((button: HTMLButtonElement, method) => {
      button.addEventListener('click', event => {
        event.preventDefault();
        button.form![method]();
      }, {once: true});
    }, method);
    const sent = waitForSubmission(page);
    await button.click();
    expect((await sent).status()).toBe(204);
    expect(submissions).toEqual(['POST']);
  });
}

test('measures synchronous dispatch in the two-origin Post fixture', async ({page}, testInfo) => {
  const frame = await openFixture(page);
  await arm(page, frame);
  const submissions = await openSubmissionSink(page, frame);
  const sampleCount = 64;
  const headroomMs = 25;
  const button = postButton(frame);
  for (let index = 0; index < sampleCount; index++) {
    const sent = waitForSubmission(page);
    await button.click();
    expect((await sent).status()).toBe(204);
  }
  expect(submissions).toHaveLength(sampleCount);
  const samples = await frame.evaluate(() => window.cutoffTestDispatchSamples);
  expect(samples).toHaveLength(sampleCount);
  expect(samples.every(sample => Number.isFinite(sample) && sample >= 0)).toBe(true);
  const worstCaseMs = Math.max(...samples);
  const timing = {
    method: 'Native performance.now from the guard capture sample through the end of the Post handler in a two-origin OOPIF',
    guard_sha256: createHash('sha256').update(readFileSync(checkedInGuard)).digest('hex'),
    sample_count: samples.length,
    samples_ms: samples,
    worst_case_ms: worstCaseMs,
    headroom_ms: headroomMs,
    minimum_admit_margin_ms: Math.ceil(worstCaseMs + headroomMs),
    configured_admit_margin_ms: margin,
  };
  const receipt = JSON.stringify(timing);
  const receiptPath = testInfo.outputPath('publishing-cutoff-timing.json');
  await writeFile(receiptPath, `${receipt}\n`);
  await testInfo.attach('publishing-cutoff-timing', {path: receiptPath, contentType: 'application/json'});
  console.log(`Publishing cutoff timing ${receipt}`);
  expect(timing.minimum_admit_margin_ms, 'Measured margin plus headroom exceeds the approved cap').toBeLessThanOrEqual(30_000);
  expect(margin, 'Configured margin must cover the worst synchronous dispatch plus headroom')
    .toBeGreaterThanOrEqual(timing.minimum_admit_margin_ms);
});

test('refuses at the margin and holds the day for a real synchronous listener overrun', async ({page}, testInfo) => {
  const frame = await openFixture(page);
  const current = await arm(page, frame);
  const submissions = await openSubmissionSink(page, frame);
  const onTime = waitForSubmission(page);
  await postButton(frame).click();
  expect((await onTime).status()).toBe(204);
  expect(submissions).toEqual(['POST']);
  await frame.waitForFunction(() => window.__balootCutoffGuard?.completion().pending === 0);
  await frame.evaluate(() => { window.cutoffTestEvents.length = 0; });
  await frame.evaluate((start) => {
    window.cutoffTestSlowListener = true;
    window.startCutoffTestClock(start);
  }, deadline - margin - 100);
  const before = Date.now();
  await postButton(frame).click();
  const overrun = Date.now() - before;
  const completion = await frame.evaluate(() => window.cutoffTestHandlerTime);
  expect(completion).toBeGreaterThanOrEqual(deadline);
  const receipt = JSON.stringify({synthetic_stall_dispatch_ms: overrun, admit_margin_ms: margin, deadline_utc_ms: deadline,
    handler_utc_ms: completion});
  await testInfo.attach('publishing-cutoff-overrun', {body: receipt, contentType: 'application/json'});
  console.log(`Publishing cutoff overrun ${receipt}`);
  // The guard re-checks at submit, even though the earlier click already passed its listener.
  expect(await events(frame)).toEqual([
    'window:pointerdown', 'window:mousedown', 'window:pointerup', 'window:mouseup',
    'window:click', 'post',
  ]);
  expect(submissions).toEqual(['POST']);
  expect(await host.readCutoffOutcome(postButton(frame), current, {
    acknowledged: true, completion_utc_ms: null, observed_utc_ms: deadline - margin - 100,
  })).toMatchObject({
    state: 'UNKNOWN', reason: 'LATE_POSSIBLE', replay: false, hold_day: true, notify_master: true,
    events: expect.arrayContaining(['target', 'bubble'].map(phase =>
      expect.objectContaining({type: 'click', phase, blocked: false, state: 'LATE_POSSIBLE'}),
    )),
  });

  await frame.goto(`${leafUrl}?fresh-margin`);
  await arm(page, frame);
  await frame.evaluate(() => { window.cutoffTestSendForm = true; });
  await postButton(frame).evaluate((button: HTMLButtonElement, start) => {
    window.cutoffTestSlowListener = true;
    window.startCutoffTestClock(start);
    button.click();
  }, deadline - margin);
  expect(await events(frame)).toEqual([]);
  expect(await frame.evaluate(() => window.cutoffTestHandlerTime)).toBeNull();
  expect(submissions).toEqual(['POST']);
  expect(await observations(frame)).toContainEqual(expect.objectContaining({
    type: 'click', reason: 'ADMISSION_MARGIN', state: 'NEAR_CUTOFF', blocked: true,
  }));
});

test('each late receipt holds independently of an earlier successful observation', async ({page}) => {
  const frame = await openFixture(page);
  const current = await arm(page, frame);
  await click(frame);
  await frame.waitForFunction(() => window.__balootCutoffGuard?.completion().pending === 0);
  const early = {acknowledged: true, completion_utc_ms: deadline - 1, network_submit_utc_ms: deadline - 1,
    observed_utc_ms: deadline - 1};
  expect(await host.readCutoffOutcome(postButton(frame), current, early)).toMatchObject({hold_day: false});
  for (const field of ['completion_utc_ms', 'network_submit_utc_ms', 'observed_utc_ms'] as const) {
    expect(await host.readCutoffOutcome(postButton(frame), current, {...early, [field]: deadline})).toMatchObject({
      state: 'UNKNOWN', reason: 'LATE_POSSIBLE', replay: false, hold_day: true, notify_master: true,
    });
  }
});

for (const unavailable of ['navigation', 'removed control', 'pending renderer timer'] as const) {
  test(`holds the day when completion is unavailable after ${unavailable}`, async ({page}) => {
    const frame = await openFixture(page, false, initScript, unavailable === 'pending renderer timer');
    const current = await arm(page, frame);
    await click(frame);
    expect(await events(frame)).toContain('post');
    if (unavailable === 'navigation') await frame.goto(`${leafUrl}?new-document`);
    if (unavailable === 'removed control') await postButton(frame).evaluate(node => node.remove());
    if (unavailable === 'pending renderer timer') {
      expect(await frame.evaluate(() => window.__balootCutoffGuard!.completion().pending)).toBeGreaterThan(0);
    }
    const outcome = await host.readCutoffOutcome(postButton(frame), current, {
      acknowledged: true, completion_utc_ms: deadline - 1, observed_utc_ms: deadline - 1,
    });
    expect(outcome).toMatchObject({state: 'UNKNOWN', reason: 'LATE_POSSIBLE', replay: false, hold_day: true, notify_master: true});
    if (unavailable !== 'pending renderer timer') expect(outcome.events).toBeNull();
  });
}

test('latches a sparse rollback across fractional monotonic samples', async ({page}) => {
  const frame = await openFixture(page);
  await arm(page, frame);
  await setClock(frame, anchor, 0.10);
  expect(await frame.evaluate(() => window.__balootCutoffGuard!.read().armed)).toBe(true);
  // Stalled-clock fixtures must exceed the 1 ms tolerance used for real-clock quantization jitter.
  await setClock(frame, anchor + 1997, 2000);
  await click(frame);
  expect(await events(frame)).toEqual([]);
  expect(await observations(frame)).toContainEqual(expect.objectContaining({
    type: 'click', blocked: true, reason: 'CLOCK_DISCONTINUITY',
  }));
});

for (const [reason, wall, elapsed] of [
  ['CLOCK_DISCONTINUITY', anchor - 1, 1],
  ['CLOCK_DISCONTINUITY', anchor + 1500, 2000],
  // Keep synthetic wall lag beyond the 1 ms quantization tolerance, rather than matching healthy jitter.
  ['CLOCK_DISCONTINUITY', anchor + 1998, 2000],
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
