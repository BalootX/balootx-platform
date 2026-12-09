function installCutoffGuard(config) {
  "use strict";

  const {deadline_ms, deadline_sha256, uncertainty_ms, admit_margin_ms, authorization_token} = config;
  if (Object.hasOwn(window, "__balootCutoffGuard")) return;

  const version = 1;
  const drift_limit_ms = 1000;
  const wallNow = Date.now.bind(Date);
  const monotonicNow = performance.now.bind(performance);
  const monotonicAnchor = monotonicNow();
  const wallAnchor = wallNow();
  // The renderer's epoch estimate also travels across documents in the browsing context.
  const rendererOrigin = performance.timeOrigin;
  const rendererAnchor = rendererOrigin + monotonicAnchor;
  const epochAnchor = Math.max(wallAnchor, rendererAnchor);
  const random = crypto.getRandomValues.bind(crypto);
  function identity() {
    return Array.from(random(new Uint32Array(4)), word => word.toString(16).padStart(8, "0")).join("");
  }
  const document_id = identity();
  const controlIds = new WeakMap();
  function identify(control) {
    if (control?.ownerDocument !== document || !control.isConnected) return null;
    if (!controlIds.has(control)) controlIds.set(control, identity());
    return {document_id, control_id: controlIds.get(control)};
  }
  const observations = [];
  const clone = structuredClone.bind(window);
  let previousWall = wallAnchor;
  let previousMonotonic = monotonicNow();
  let clockFault = null;
  let authorizedControl = null;
  let touchDetected = false;

  function observeClock() {
    const before = monotonicNow();
    const wall_ms = wallNow();
    const monotonic_ms = monotonicNow();
    const elapsed = monotonic_ms - monotonicAnchor;
    const remaining_ms = deadline_ms - Math.max(wall_ms, epochAnchor + elapsed);
    // Quantize the two projected instants, preserving the phase of each wall-clock tick.
    const elapsedWallTicks = Math.floor(rendererOrigin + before) - Math.floor(rendererOrigin + previousMonotonic);
    if (!Number.isFinite(remaining_ms) || wall_ms < previousWall || before < previousMonotonic
        || wall_ms - previousWall < elapsedWallTicks) {
      clockFault ??= "CLOCK_DISCONTINUITY";
    } else if (Math.abs(wall_ms - wallAnchor - elapsed) > drift_limit_ms
        || Math.abs(wall_ms - rendererAnchor - elapsed) > drift_limit_ms) {
      clockFault ??= "CLOCK_DRIFT";
    }
    previousWall = wall_ms;
    previousMonotonic = monotonic_ms;
    const cutoff = remaining_ms <= 0 ? "EXPIRED" : remaining_ms <= admit_margin_ms ? "ADMISSION_MARGIN" : null;
    return {wall_ms, monotonic_ms, remaining_ms, reason: clockFault ?? cutoff};
  }

  function record(type, event_ms, clock) {
    const near = Math.abs(clock.remaining_ms) <= uncertainty_ms
      || clock.reason === "EXPIRED" || clock.reason === "ADMISSION_MARGIN";
    if (near || clock.reason) {
      observations[observations.length] = {
        type, event_ms, ...clock, blocked: clock.reason !== null, state: near ? "NEAR_CUTOFF" : "BLOCKED",
      };
    }
  }

  const stop = Function.call.bind(Event.prototype.stopImmediatePropagation);
  const prevent = Function.call.bind(Event.prototype.preventDefault);
  const schedule = window.setTimeout.bind(window);
  const activation = new Set([
    "pointerdown", "pointerup", "mousedown", "mouseup", "touchstart", "touchend",
    "click", "auxclick", "dblclick", "contextmenu", "keydown", "keyup", "keypress", "submit",
  ]);
  const admitted = new WeakMap();
  const controlActivations = new Set();
  let pending = 0;

  function touchSession(event) {
    if (navigator.maxTouchPoints !== 0 || (event?.isTrusted
        && (event.pointerType === "touch" || event.type.startsWith("touch")))) {
      touchDetected = true;
    }
    return touchDetected;
  }

  function controlIsActivating() {
    return [...controlActivations].some(event => event.eventPhase !== Event.NONE);
  }

  function activationClock(bound, event) {
    const clock = observeClock();
    const touch = touchSession(event);
    clock.reason ??= touch ? "TOUCH_SESSION" : bound ? null : "NOT_AUTHORIZED";
    return clock;
  }

  function observeLate(event, phase) {
    const clock = observeClock();
    if (clock.remaining_ms <= 0) {
      observations[observations.length] = {
        type: event.type, event_ms: event.timeStamp, ...clock, phase, blocked: false, state: "LATE_POSSIBLE",
      };
      return true;
    }
    return false;
  }

  function trackCompletion(event, eventTarget) {
    const progress = {late: false};
    admitted.set(event, progress);
    pending++;
    function atTarget(current) {
      if (current !== event) return;
      eventTarget.removeEventListener(event.type, atTarget);
      progress.late = observeLate(event, "target") || progress.late;
    }
    eventTarget.addEventListener(event.type, atTarget);
    // Later window listeners or an interrupted propagation path can outlast the bubble sample.
    schedule(() => {
      eventTarget.removeEventListener(event.type, atTarget);
      admitted.delete(event);
      controlActivations.delete(event);
      try {
        if (!progress.late) observeLate(event, "after_dispatch");
      } finally {
        pending--;
      }
    }, 0);
  }

  function checkBubble(event) {
    const progress = admitted.get(event);
    if (progress) progress.late = observeLate(event, "bubble") || progress.late;
  }

  function checkEvent(event) {
    if (event.type.startsWith("key") && !["Enter", " ", "Spacebar"].includes(event.key)) return;
    const isActivation = activation.has(event.type);
    const path = event.composedPath();
    const postControlEvent = authorizedControl?.isConnected && path.includes(authorizedControl);
    // The trusted default submit can follow propagation of the approved click.
    const submitFromControl = event.type === "submit" && authorizedControl?.isConnected && event.target === authorizedControl.form
      && (event.submitter == null || event.submitter === authorizedControl)
      && (controlIsActivating() || (event.submitter === authorizedControl
          && [...controlActivations].some(activation => activation.type === "click")));
    const bound = event.type === "submit" ? submitFromControl : postControlEvent;
    const clock = activationClock(bound && (!isActivation || event.isTrusted), event);
    if (clock.reason) {
      stop(event);
      prevent(event);
    } else if (isActivation) {
      if (postControlEvent && (event.type === "click" || event.type === "keydown" || event.type === "keyup")) {
        controlActivations.add(event);
      }
      trackCompletion(event, path[0]);
    }
    if (isActivation) record(event.type, event.timeStamp, clock);
  }

  const events = [
    "pointerdown", "pointerup", "pointercancel", "pointermove", "pointerrawupdate",
    "pointerover", "pointerout", "pointerenter", "pointerleave", "gotpointercapture", "lostpointercapture",
    "mousedown", "mouseup", "mousemove", "mouseover", "mouseout", "mouseenter", "mouseleave",
    "touchstart", "touchend", "touchcancel", "touchmove",
    "click", "auxclick", "dblclick", "contextmenu", "keydown", "keyup", "keypress", "submit",
  ];
  for (const type of events) {
    window.addEventListener(type, checkEvent, {capture: true, passive: false});
  }
  for (const type of activation) {
    window.addEventListener(type, checkBubble);
  }

  // submit() skips the submit event. requestSubmit() can run validation before it emits one.
  const form = HTMLFormElement.prototype;
  for (const type of ["submit", "requestSubmit"]) {
    const invoke = Function.call.bind(form[type]);
    Object.defineProperty(form, type, {
      value: function (...args) {
        const bound = controlIsActivating() && authorizedControl?.isConnected && this === authorizedControl.form
          && (args[0] == null || args[0] === authorizedControl);
        const clock = activationClock(bound);
        const name = `form.${type}`;
        record(name, null, clock);
        if (clock.reason) return;
        try {
          return invoke(this, ...args);
        } finally {
          observeLate({type: name, timeStamp: null}, "form_return");
        }
      },
    });
  }

  Object.defineProperty(window, "__balootCutoffGuard", {
    value: Object.freeze({
      read: () => ({
        version, deadline_sha256, deadline_ms, admit_margin_ms, document_id,
        max_touch_points: navigator.maxTouchPoints, armed: observeClock().reason === null,
      }),
      identify,
      authorize: (token, expectedDocument, expectedControl, control) => {
        const current = identify(control);
        if (token !== authorization_token || document_id !== expectedDocument || authorizedControl !== null
            || !current || current.control_id !== expectedControl || touchSession()
            || observeClock().reason) return false;
        authorizedControl = control;
        return true;
      },
      observations: () => clone(observations),
      completion: () => ({document_id, pending, events: clone(observations)}),
    }),
  });
}
