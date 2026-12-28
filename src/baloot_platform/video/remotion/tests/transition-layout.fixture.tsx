import React from "react";
import {Artifact, Composition, getInputProps, registerRoot, useCurrentFrame} from "remotion";
import {ProfessionalDecisionClip} from "../src/professional-decision-clip";

type FixtureProps = React.ComponentProps<typeof ProfessionalDecisionClip> & {
  overlapFrame?: number;
  compositionScale?: number;
};

const SyntheticDecisionClip = ({overlapFrame, compositionScale, ...props}: FixtureProps) => {
  const frame = useCurrentFrame();
  const {height, fps} = props.bundle.render;
  const pulse = overlapFrame === undefined ? 0 : Math.max(0, 1 - Math.abs(frame - overlapFrame) / (fps / 2));
  const [countdown, setCountdown] = React.useState<string | null>(null);
  React.useLayoutEffect(() => {
    setCountdown(document.querySelector(".decision-prompt .timer > span")?.textContent ?? null);
  }, [frame]);
  React.useLayoutEffect(() => {
    if (!pulse) return;
    const root = document.querySelector(".canvas.majlis");
    const notice = root?.querySelector(".rhead.research-notice");
    const prompt = root?.querySelector<HTMLElement>(".decision-prompt");
    const pill = prompt?.querySelector(".ask");
    if (!root || !notice || !prompt || !pill) throw new Error("Synthetic prompt and notice bounds are required");
    const band = notice.getBoundingClientRect();
    const ask = pill.getBoundingClientRect();
    const dy = band.top + (band.height - ask.height) / 2 - ask.top;
    const scale = root.getBoundingClientRect().height / height;
    prompt.style.translate = `0 ${dy * pulse / scale}px`;
    return () => { prompt.style.removeProperty("translate"); };
  }, [height, pulse]);
  return <>
    <ProfessionalDecisionClip {...props} />
    {compositionScale !== undefined && <style>{`.canvas.majlis { transform: scale(${compositionScale}); transform-origin: top left; }`}</style>}
    {countdown !== null && <Artifact filename="countdown.txt" content={countdown} />}
  </>;
};

function FixtureRoot() {
  const props = getInputProps<FixtureProps>();
  const {width, height, fps} = props.bundle.render;
  return <Composition id="SyntheticDecisionClip" component={SyntheticDecisionClip} defaultProps={props}
    width={width} height={height} fps={fps} durationInFrames={props.bundle.timeline.totalFrames} />;
}

registerRoot(FixtureRoot);
