(function installCutoffGuard({deadline_ms, deadline_sha256, uncertainty_ms, admit_margin_ms, authorization_token}) {
  "use strict";

  if (Object.hasOwn(window, "__balootCutoffGuard")) return;

  const version = 1;
  const drift_limit_ms = 1000;
  const wallNow = Date.now.bind(Date);
  const monotonicNow = performance.now.bind(performance);
  const monotonicAnchor = monotonicNow();
  const wallAnchor = wallNow();
  // The renderer's epoch estimate also travels across documents in the browsing context.
  const rendererAnchor = performance.timeOrigin + monotonicAnchor;
  const epochAnchor = Math.max(wallAnchor, rendererAnchor);
  const random = crypto.getRandomValues(new Uint32Array(4));
  const document_id = Array.from(random, word => word.toString(16).padStart(8, "0")).join("");
  const observations = [];
  const clone = structuredClone.bind(window);
  let previousWall = wallAnchor;
  let previousMonotonic = monotonicNow();
  let clockFault = null;
  let authorizedControl = null;

  function observeClock() {
    const before = monotonicNow();
    const wall_ms = wallNow();
    const monotonic_ms = monotonicNow();
    const elapsed = monotonic_ms - monotonicAnchor;
    const remaining_ms = deadline_ms - Math.max(wall_ms, epochAnchor + elapsed);
    // Wall samples are integer milliseconds. Bracket each to detect an offset step between sparse reads.
    if (!Number.isFinite(remaining_ms) || wall_ms < previousWall || before < previousMonotonic
        || wall_ms - previousWall + 1 < before - previousMonotonic) {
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
    const near = Math.abs(clock.remaining_ms) <= uncertainty_ms;
    if (near || clock.reason) {
      observations[observations.length] = {
        type, event_ms, ...clock, blocked: clock.reason !== null, state: near ? "NEAR_CUTOFF" : "BLOCKED",
      };
    }
  }

  const stop = Function.call.bind(Event.prototype.stopImmediatePropagation);
  const prevent = Function.call.bind(Event.prototype.preventDefault);
  function activationClock() {
    const clock = observeClock();
    clock.reason ??= authorizedControl?.isConnected ? null : "NOT_AUTHORIZED";
    return clock;
  }

  function checkEvent(event) {
    if (event.type.startsWith("key") && !["Enter", " ", "Spacebar"].includes(event.key)) return;
    const clock = activationClock();
    if (clock.reason) {
      stop(event);
      prevent(event);
    }
    record(event.type, event.timeStamp, clock);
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

  // submit() skips the submit event. requestSubmit() can run validation before it emits one.
  const form = HTMLFormElement.prototype;
  for (const type of ["submit", "requestSubmit"]) {
    const invoke = Function.call.bind(form[type]);
    Object.defineProperty(form, type, {
      value: function (...args) {
        const clock = activationClock();
        record(`form.${type}`, null, clock);
        if (!clock.reason) return invoke(this, ...args);
      },
    });
  }

  Object.defineProperty(window, "__balootCutoffGuard", {
    value: Object.freeze({
      read: () => ({
        version, deadline_sha256, deadline_ms, admit_margin_ms, document_id,
        max_touch_points: navigator.maxTouchPoints, armed: observeClock().reason === null,
      }),
      authorize: (token, expectedDocument, control) => {
        if (token !== authorization_token || document_id !== expectedDocument || authorizedControl !== null
            || control?.ownerDocument !== document || !control.isConnected || navigator.maxTouchPoints !== 0
            || observeClock().reason) return false;
        authorizedControl = control;
        return true;
      },
      observations: () => clone(observations),
    }),
  });
})
