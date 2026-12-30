(expectedMargin => {
  const handshakeFields = new Set([
    "status", "reason", "version", "deadline_sha256", "deadline_ms", "target", "admit_margin_ms",
    "expected_frames", "armed_frames", "expected_targets", "armed_targets", "max_touch_points", "touch_emulation",
    "post_frame_id", "post_target_id", "post_control_id",
  ]);
  const targetFields = new Set(["tab_id", "document_id", "target_id"]);

  function exactFields(value, fields) {
    if (!value || typeof value !== "object" || Array.isArray(value)) return false;
    const keys = Object.keys(value);
    return keys.length === fields.size && keys.every(key => fields.has(key));
  }

  function identity(value) {
    return typeof value === "string" && value.length > 0 && !/\s/.test(value);
  }

  function sameCensus(expected, armed) {
    if (!Array.isArray(expected) || !Array.isArray(armed) || !expected.length || expected.length !== armed.length) return false;
    const ids = new Set(expected);
    return expected.every(identity) && ids.size === expected.length && new Set(armed).size === armed.length
      && armed.every(id => ids.has(id));
  }

  function readyHandshake(snapshot) {
    if (!exactFields(snapshot, handshakeFields) || !exactFields(snapshot.target, targetFields)) return false;
    const {target, expected_frames, armed_frames, expected_targets, armed_targets} = snapshot;
    return snapshot.status === "READY" && snapshot.reason === null && snapshot.version === 1
      && typeof snapshot.deadline_sha256 === "string" && /^[0-9a-f]{64}$/.test(snapshot.deadline_sha256)
      && Number.isSafeInteger(snapshot.deadline_ms) && snapshot.admit_margin_ms === expectedMargin
      && snapshot.touch_emulation === false && snapshot.max_touch_points === 0
      && Object.values(target).every(identity) && snapshot.post_control_id === target.target_id
      && sameCensus(expected_frames, armed_frames) && sameCensus(expected_targets, armed_targets)
      && expected_frames.every(frame => frame.split("/").length === 2 && frame.split("/").every(identity))
      && new Set(expected_frames.map(frame => frame.split("/")[0])).size === expected_frames.length
      && identity(snapshot.post_frame_id) && expected_frames.some(frame => frame.split("/")[0] === snapshot.post_frame_id)
      && expected_targets.includes(target.tab_id) && expected_targets.includes(snapshot.post_target_id);
  }

  async function ownedTargets(browser, root) {
    const {targetInfos} = await browser.send("Target.getTargets", {
      filter: [{type: "page"}, {type: "iframe"}, {exclude: true}],
    });
    const targets = new Map(targetInfos.map(info => [info.targetId, info]));
    if (!targets.has(root.targetId)) throw new Error("The owned page is absent from the CDP census");
    const ids = new Set([root.targetId]);
    for (const info of targetInfos) {
      if (info.type !== "iframe") continue;
      if (info.browserContextId && root.browserContextId && info.browserContextId !== root.browserContextId) continue;
      const visited = new Set();
      let ancestor = info;
      while (ancestor.type === "iframe") {
        if (visited.has(ancestor.targetId)) throw new Error("Cycle in the CDP target census");
        visited.add(ancestor.targetId);
        ancestor = targets.get(ancestor.parentId);
        if (!ancestor) throw new Error("Unresolved iframe ancestry in the CDP target census");
      }
      if (ancestor.targetId === root.targetId) ids.add(info.targetId);
    }
    return [...ids].sort();
  }

  async function readTarget(session) {
    const contexts = new Map();
    session.on("Runtime.executionContextCreated", ({context}) => {
      if (context.auxData?.isDefault) contexts.set(context.auxData.frameId, context.id);
    });
    await session.send("Runtime.enable");
    const {frameTree} = await session.send("Page.getFrameTree");
    const frame_ids = [];
    const frameRecords = [];
    function visit({frame, childFrames = []}) {
      frame_ids.push(frame.id);
      const contextId = contexts.get(frame.id);
      if (contextId !== undefined) frameRecords.push({frame, contextId});
      for (const child of childFrames) visit(child);
    }
    visit(frameTree);
    if (!frameRecords.some(({frame}) => frame.id === frameTree.frame.id)) {
      throw new Error("The target's root document could not be read");
    }
    return {
      frame_ids,
      frames: await Promise.all(frameRecords.map(async ({frame, contextId}) => {
        const {result, exceptionDetails} = await session.send("Runtime.evaluate", {
          contextId,
          expression: "({guard: globalThis.__balootCutoffGuard?.read() ?? null, touch: navigator.maxTouchPoints})",
          returnByValue: true,
        });
        if (exceptionDetails || !result.value) throw new Error("The frame's current document could not be read");
        return {frame, ...result.value};
      })),
    };
  }

  async function readCutoffHandshake(page, {
    target, postControl, version, deadline_sha256, admit_margin_ms, touch_emulation,
  }) {
    const sessions = [];
    let changed = false;
    const invalidate = () => { changed = true; };
    const frameEvents = ["frameattached", "framedetached", "framenavigated"];
    for (const event of frameEvents) page.on(event, invalidate);
    try {
      const context = page.context();
      const browser = await context.browser().newBrowserCDPSession();
      sessions.push(browser);
      const primary = await context.newCDPSession(page);
      sessions.push(primary);
      const {targetInfo: root} = await primary.send("Target.getTargetInfo");
      const expected_targets = await ownedTargets(browser, root);
      const frameTargets = new Map([[root.targetId, primary]]);
      const playbackFrames = page.frames();
      for (const frame of playbackFrames) {
        if (frame === page.mainFrame()) continue;
        let channel;
        try {
          channel = await context.newCDPSession(frame);
        } catch (error) {
          if (String(error).includes("does not have a separate CDP session")) continue;
          throw error;
        }
        sessions.push(channel);
        const {targetInfo} = await channel.send("Target.getTargetInfo");
        frameTargets.set(targetInfo.targetId, channel);
      }

      const frames = new Map();
      const allFrameIds = new Set();
      const armed_targets = [];
      for (const [id, session] of frameTargets) {
        const result = await readTarget(session);
        for (const frameId of result.frame_ids) allFrameIds.add(frameId);
        let armed = true;
        for (const {frame, guard, touch} of result.frames) {
          if (frames.has(frame.id)) throw new Error("Duplicate CDP frame identity");
          const ready = guard?.armed === true && guard.version === version && guard.deadline_sha256 === deadline_sha256
            && guard.admit_margin_ms === admit_margin_ms && /^[0-9a-f]{32}$/.test(guard.document_id);
          frames.set(frame.id, {key: frame.id + "/" + frame.loaderId, guard, ready, touch, target_id: id});
          armed &&= ready;
        }
        if (armed) armed_targets.push(id);
      }
      const control = await postControl.evaluate(node =>
        node.ownerDocument.defaultView?.__balootCutoffGuard?.identify(node) ?? null,
      );
      const postFrames = [...frames].filter(([, state]) => control && state.guard?.document_id === control.document_id);
      const post_frame_id = postFrames.length === 1 ? postFrames[0][0] : null;
      const max_touch_points = Math.max(...[...frames.values()].map(state =>
        Number.isSafeInteger(state.touch) && state.touch >= 0 ? state.touch : Infinity,
      ));
      const expected_frames = [...allFrameIds].sort().map(id => frames.get(id)?.key ?? id);
      const armed_frames = [...frames.values()].filter(state => state.ready).map(state => state.key).sort();
      const currentTargets = await ownedTargets(browser, root);
      const currentFrames = page.frames();
      const stable = !changed && currentTargets.join() === expected_targets.join()
        && playbackFrames.length === currentFrames.length && playbackFrames.every(frame => currentFrames.includes(frame));
      const complete = frames.size > 0 && allFrameIds.size === frames.size && frames.size === playbackFrames.length
        && expected_frames.length === armed_frames.length && frameTargets.size === expected_targets.length
        && expected_targets.every(id => armed_targets.includes(id));
      const bound = control !== null && target?.tab_id === root.targetId && target?.document_id === control.document_id
        && target.target_id === control.control_id && post_frame_id !== null;
      const desktop = touch_emulation === false && max_touch_points === 0;
      const reason = !stable ? "FRAME_TOPOLOGY_CHANGED"
        : admit_margin_ms !== expectedMargin ? "ADMISSION_POLICY_MISMATCH"
        : !complete ? "INCOMPLETE_GUARD"
        : !bound ? "POST_DOCUMENT_MISMATCH"
        : !desktop ? "TOUCH_SESSION" : null;
      const snapshot = {
        status: reason ? "HOLD" : "READY", reason, version, deadline_sha256, admit_margin_ms,
        target: target ? {tab_id: target.tab_id, document_id: target.document_id, target_id: target.target_id} : null,
        expected_frames, armed_frames,
        expected_targets, armed_targets: armed_targets.sort(), max_touch_points, touch_emulation,
        post_frame_id, post_target_id: frames.get(post_frame_id)?.target_id ?? null,
        post_control_id: control?.control_id ?? null,
        deadline_ms: frames.get(post_frame_id)?.guard?.deadline_ms ?? null,
      };
      if (snapshot.status === "READY" && !readyHandshake(snapshot)) {
        return {...snapshot, status: "HOLD", reason: "INCOMPLETE_GUARD"};
      }
      return snapshot;
    } catch {
      // Missing CDP scope, unstable documents and inaccessible frames all require HOLD.
      return null;
    } finally {
      for (const event of frameEvents) page.off(event, invalidate);
      await Promise.allSettled(sessions.map(session => session.detach()));
    }
  }

  async function authorizeCutoffTarget(postControl, snapshot, token) {
    if (!readyHandshake(snapshot)) return false;
    try {
      return await postControl.evaluate((node, {token, snapshot}) => {
        const guard = node.ownerDocument.defaultView?.__balootCutoffGuard;
        const state = guard?.read();
        if (!state?.armed || state.version !== snapshot.version || state.deadline_sha256 !== snapshot.deadline_sha256
            || state.deadline_ms !== snapshot.deadline_ms || state.admit_margin_ms !== snapshot.admit_margin_ms) {
          return false;
        }
        return guard.authorize(token, snapshot.target.document_id, snapshot.post_control_id, node) === true;
      }, {token, snapshot});
    } catch {
      return false;
    }
  }

  async function readCutoffOutcome(postControl, snapshot, {
    acknowledged, completion_utc_ms, network_submit_utc_ms, observed_utc_ms,
  }) {
    let completion = null;
    try {
      if (await postControl.count() === 1) {
        completion = await postControl.evaluate((node, documentId) => {
          const receipt = node.ownerDocument.defaultView?.__balootCutoffGuard?.completion();
          return receipt?.document_id === documentId ? receipt : null;
        }, snapshot.target.document_id);
      }
    } catch {
      // A possible press stays UNKNOWN when its document or receipt cannot be read.
    }
    const events = Array.isArray(completion?.events) ? completion.events : null;
    const timestamps = [completion_utc_ms, network_submit_utc_ms, observed_utc_ms].filter(Number.isFinite);
    const late = !events || completion.pending !== 0 || !Number.isFinite(snapshot?.deadline_ms) || timestamps.length === 0
      || timestamps.some(time => time >= snapshot.deadline_ms)
      || (events?.some(event => event.state === "LATE_POSSIBLE") ?? false);
    const near = events?.some(event => event.state === "NEAR_CUTOFF") ?? false;
    return {
      state: "UNKNOWN", replay: false, hold_day: late, notify_master: late, events,
      reason: late ? "LATE_POSSIBLE" : near ? "NEAR_CUTOFF" : !acknowledged ? "RECEIPT_UNCERTAIN" : "RECONCILE",
    };
  }

  async function observeCutoffDispatch(postControl, snapshot, enqueueOnce, readOnlyReceipt) {
    if (!readyHandshake(snapshot)) throw new Error("A valid guard handshake is required before dispatch");
    let acknowledged = false;
    try {
      // The native transport owns the enqueue fence and acknowledgement deadline.
      acknowledged = await enqueueOnce() === true;
    } catch {
      // A lost acknowledgement still requires a read-only outcome and no replay.
    }
    let receipt;
    try {
      receipt = await readOnlyReceipt();
    } catch {
      receipt = null;
    }
    return readCutoffOutcome(postControl, snapshot, {...receipt, acknowledged});
  }

  return Object.freeze({readCutoffHandshake, authorizeCutoffTarget, readCutoffOutcome, observeCutoffDispatch});
})
