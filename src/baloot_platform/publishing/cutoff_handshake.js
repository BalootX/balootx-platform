(async function readCutoffHandshake(page, target, version, deadline_sha256) {
  let changed = false;
  const invalidate = () => { changed = true; };
  const frameEvents = ["frameattached", "framedetached", "framenavigated"];
  for (const event of frameEvents) page.on(event, invalidate);
  try {
    const frames = page.frames();
    if (frames.length === 0 || target == null) return null;
    const states = await Promise.all(frames.map(frame => frame.evaluate(
      () => window.__balootCutoffGuard?.read() ?? null,
    )));
    const current = new Set(page.frames());
    if (changed || frames.length !== current.size || frames.some(frame => !current.has(frame))) return null;
    if (states.some(state => !state || !/^[0-9a-f]{32}$/.test(state.document_id))) return null;

    const expected_frames = states.map(state => state.document_id);
    if (new Set(expected_frames).size !== frames.length) return null;
    const armed_frames = states.filter(state =>
      state.armed === true && state.version === version && state.deadline_sha256 === deadline_sha256,
    ).map(state => state.document_id);
    return {version, deadline_sha256, target, expected_frames, armed_frames};
  } catch {
    // A closed or changing browsing context cannot provide a complete handshake.
    return null;
  } finally {
    for (const event of frameEvents) page.off(event, invalidate);
  }
})
