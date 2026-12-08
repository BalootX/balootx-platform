import React from "react";
import {Artifact, Composition, getInputProps, registerRoot, useCurrentFrame} from "remotion";
import {ProfessionalDecisionClip} from "../src/professional-decision-clip";

type FixtureProps = React.ComponentProps<typeof ProfessionalDecisionClip> & {
  overlapFrame?: number;
};

const SyntheticDecisionClip = ({overlapFrame, ...props}: FixtureProps) => {
  const frame = useCurrentFrame();
  const {fps} = props.bundle.render;
  const pulse = overlapFrame === undefined ? 0 : Math.max(0, 1 - Math.abs(frame - overlapFrame) / (fps / 2));
  const [countdown, setCountdown] = React.useState<string | null>(null);
  const [safeAreaGeometry, setSafeAreaGeometry] = React.useState<string | null>(null);
  React.useLayoutEffect(() => {
    setCountdown(document.querySelector(".decision-prompt .timer > span")?.textContent ?? null);
    const canvas = document.querySelector(".canvas")?.getBoundingClientRect();
    if (!canvas) return;
    const selectors = {
      hand: ".observer-hand .card",
      table: ".play-table",
      prompt: ".decision-prompt .ask",
      reveal: ".reason.is-answer-only",
      namePills: ".seat-dock .seat, .viewer-identity .seat",
    };
    setSafeAreaGeometry(JSON.stringify(Object.fromEntries(Object.entries(selectors).map(([key, selector]) => [
      key, Array.from(document.querySelectorAll(selector), element => {
        const {left, top, right, bottom} = element.getBoundingClientRect();
        return {left: left - canvas.left, top: top - canvas.top, right: right - canvas.left, bottom: bottom - canvas.top};
      }),
    ]))));
  }, [frame]);
  return <>
    <ProfessionalDecisionClip {...props} />
    {pulse > 0 && <style>{`.decision-prompt { top: calc(var(--prompt-top) + ${pulse} * (var(--safe-top) + 12px - var(--prompt-top))); }`}</style>}
    {countdown !== null && <Artifact filename="countdown.txt" content={countdown} />}
    {safeAreaGeometry !== null && <Artifact filename="safe-area-geometry.json" content={safeAreaGeometry} />}
  </>;
};

function FixtureRoot() {
  const props = getInputProps<FixtureProps>();
  const {width, height, fps} = props.bundle.render;
  return <Composition id="SyntheticDecisionClip" component={SyntheticDecisionClip} defaultProps={props}
    width={width} height={height} fps={fps} durationInFrames={props.bundle.timeline.totalFrames} />;
}

registerRoot(FixtureRoot);
