import React from "react";
import {
  AbsoluteFill,
  interpolate,
  OffthreadVideo,
  Sequence,
  staticFile,
  useCurrentFrame,
} from "remotion";
import type {MultiAngleProps, MultiAngleSegment} from "./types";

const Segment: React.FC<{
  segment: MultiAngleSegment;
  incomingFrames: number;
  outgoingFrames: number;
  palette: Record<string, string>;
  fontFamily: string;
}> = ({segment, incomingFrames, outgoingFrames, palette, fontFamily}) => {
  const frame = useCurrentFrame();
  const duration = segment.sourceEndFrame - segment.sourceStartFrame;
  const incomingOpacity = incomingFrames === 0
    ? 1
    : interpolate(frame, [0, incomingFrames], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      });
  const outgoingOpacity = outgoingFrames === 0
    ? 1
    : interpolate(frame, [duration - outgoingFrames - 1, duration - 1], [1, 0], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      });
  const markerOpacity = interpolate(frame, [0, 8, 72, 88], [0, 1, 1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });

  return (
    <AbsoluteFill style={{backgroundColor: palette.w3 ?? "#041411", opacity: Math.min(incomingOpacity, outgoingOpacity)}}>
      <OffthreadVideo
        src={staticFile(segment.sourceName)}
        trimBefore={segment.sourceStartFrame}
        trimAfter={segment.sourceEndFrame}
        volume={Math.min(incomingOpacity, outgoingOpacity)}
        style={{height: "100%", width: "100%", objectFit: "cover"}}
      />
      <div
        aria-label={segment.perspectiveName}
        style={{
          position: "absolute",
          top: 190,
          left: 72,
          minWidth: 176,
          height: 56,
          padding: "0 24px",
          border: `1px solid ${palette.brass ?? "#E0B653"}`,
          borderRadius: 28,
          background: palette.w3 ?? "#041411",
          color: palette.sand ?? "#FFF8E8",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          gap: 12,
          direction: "rtl",
          fontFamily,
          fontSize: 28,
          fontWeight: 650,
          lineHeight: 1,
          opacity: markerOpacity,
          boxShadow: `0 6px 14px ${palette.ink ?? "#000000"}66`,
        }}
      >
        <span style={{color: palette.accent ?? palette.brass ?? "#E0B653", fontSize: 22}}>◉</span>
        <span>{segment.perspectiveName}</span>
      </div>
    </AbsoluteFill>
  );
};

export const MultiAngleComposition: React.FC<MultiAngleProps> = ({plan}) => {
  const palette = plan.palette ?? {};
  const fontFamily = plan.fontFamily ?? "NotoSansArabic, sans-serif";
  let start = 0;
  return (
    <AbsoluteFill style={{backgroundColor: palette.w3 ?? "#041411"}}>
      <style>{`@font-face{font-family:NotoSansArabic;src:url('${staticFile("fonts/NotoSansArabic-Regular.ttf")}')}@font-face{font-family:NotoSansArabic;src:url('${staticFile("fonts/NotoSansArabic-Bold.ttf")}');font-weight:700}`}</style>
      {plan.segments.map((segment, index) => {
        const duration = segment.sourceEndFrame - segment.sourceStartFrame;
        const incoming = segment.transition === "fade" ? Math.floor(segment.transitionFrames / 2) : 0;
        const next = plan.segments[index + 1];
        const outgoing = next?.transition === "fade" ? Math.ceil(next.transitionFrames / 2) : 0;
        const from = start;
        start += duration;
        return (
          <Sequence key={`${segment.ordinal}-${segment.sourceName}`} from={from} durationInFrames={duration}>
            <Segment segment={segment} incomingFrames={incoming} outgoingFrames={outgoing} palette={palette} fontFamily={fontFamily} />
          </Sequence>
        );
      })}
    </AbsoluteFill>
  );
};
