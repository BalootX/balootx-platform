import React from "react";
import {Artifact, cancelRender, Composition, continueRender, delayRender, getInputProps, registerRoot, useCurrentFrame} from "remotion";
import {visibleBounds} from "../src/layout-geometry";
import {ProfessionalDecisionClip} from "../src/professional-decision-clip";

type FixtureProps = React.ComponentProps<typeof ProfessionalDecisionClip> & {
  overlapFrame?: number;
};

const SyntheticDecisionClip = ({overlapFrame, ...props}: FixtureProps) => {
  const frame = useCurrentFrame();
  const {width, height, fps} = props.bundle.render;
  const pulse = overlapFrame === undefined ? 0 : Math.max(0, 1 - Math.abs(frame - overlapFrame) / (fps / 2));
  const [countdown, setCountdown] = React.useState<string | null>(null);
  const [noticeText, setNoticeText] = React.useState<string | null>(null);
  const [safeAreaGeometry, setSafeAreaGeometry] = React.useState<string | null>(null);
  const [captureHandle] = React.useState(() => delayRender("measure synthetic clip safe area"));
  React.useLayoutEffect(() => {
    setCountdown(document.querySelector(".decision-prompt .timer > span")?.textContent ?? null);
    const capture = async () => {
      await document.fonts.ready;
      await Promise.all(Array.from(document.images, image => image.decode()));
      const root = document.querySelector(".canvas");
      if (!root) throw new Error("synthetic clip canvas is missing");
      const canvas = root.getBoundingClientRect();
      if (!canvas.width || !canvas.height) throw new Error("synthetic clip canvas is unmeasured");
      const scaleX = width / canvas.width;
      const scaleY = height / canvas.height;
      const selectors = {
        hand: ".observer-hand .card",
        table: ".play-table",
        deck: ".setup-deck .deck",
        prompt: ".decision-prompt .ask",
        reveal: ".reveal-reason .reason",
        namePills: ".seat-dock .seat, .viewer-identity .seat",
        played: ".trick-zone .played.card",
        seatElements: ".seat-dock .back, .tag, .tag .pcard, .call, .call .pcard, .ptray, .project-badge",
        setupCallouts: ".call-setup",
        eastPurchaseCard: ".row-east .buyer .pcard",
        eastPill: ".row-east .seat",
        viewerPill: ".viewer-identity.is-reveal .seat",
      };
      const measure = (selector: string, includeDescendants = false) =>
        Array.from(root.querySelectorAll(selector), element => {
          const {visible, left, top, right, bottom} = visibleBounds(element, root, includeDescendants);
          return {visible, left: (left - canvas.left) * scaleX, top: (top - canvas.top) * scaleY,
            right: (right - canvas.left) * scaleX, bottom: (bottom - canvas.top) * scaleY};
        });
      const bounds = Object.fromEntries(Object.entries(selectors).map(([key, selector]) => [
        key, measure(selector).filter(({visible}) => visible),
      ]));
      // Keep the additional essential roles beside the existing gate evidence.
      const essential = {
        answerBadge: measure(selectors.reveal),
        cards: measure("img.card"),
        callouts: measure(".call, .ptray-label, .project-badge", true),
      };
      const seatElementSelectors = {
        namePill: selectors.namePills,
        back: ".seat-dock .back",
        roleBadge: ".tag",
        callBubble: ".call",
        projectTray: ".ptray",
        projectLabel: ".ptray-label",
        projectBadge: ".project-badge",
      };
      const seatElements = Object.entries(seatElementSelectors).flatMap(([role, selector]) => {
        const elements = Array.from(root.querySelectorAll(selector));
        return measure(selector, true).map((box, index) => {
          const element = elements[index];
          const side = element.closest(".row-west, .row-east");
          const seat = side ? (side.classList.contains("row-west") ? "west" : "east") : null;
          return {...box, role, seat, classes: element.getAttribute("class")};
        }).filter(({visible}) => visible);
      });
      const sideNameLines = Array.from(root.querySelectorAll(".row-west .name, .row-east .name"), name => {
        const range = document.createRange();
        range.selectNodeContents(name);
        return new Set(Array.from(range.getClientRects(), rect => rect.top)).size;
      });
      const pairSelectors = {
        notice: [".rhead.research-notice"],
        hud: [".broadcast-hud"],
        namePill: [selectors.namePills],
        roleBadge: [".tag"],
        announcement: [".call"],
        projectTray: [".ptray"],
        projectBadge: [".project-badge"],
        prompt: [selectors.prompt],
        choices: [".decision-choices"],
        answer: [selectors.reveal],
        back: [".seat-dock .back", ".back-stack"],
        handCard: [selectors.hand, ".observer-hand"],
        playedCard: [selectors.played, ".trick-zone"],
        setupCard: [".setup-deck .deck, .setup-deck .purchase-card", ".setup-deck"],
        social: [".social"],
      } as const;
      const pairedRoles = Object.entries(pairSelectors).flatMap(([role, [selector, stackSelector]]) => {
        const stacks = stackSelector ? Array.from(root.querySelectorAll(stackSelector)) : [];
        const elements = Array.from(root.querySelectorAll(selector));
        return measure(selector, true).flatMap((box, index) => {
          if (!box.visible) return [];
          const element = elements[index];
          const placement = (role === "roleBadge" ? element.parentElement : element)?.getAttribute("class")
            ?.match(/(?:call-at|tray-at|tags)-(north|west|south|east)/);
          const stack = stackSelector ? stacks.indexOf(element.closest(stackSelector)!) : -1;
          return [{...box, id: `${role}:${index}`, role, seat: placement?.[1],
            projectAnnouncement: element.classList.contains("call-proj"),
            stack: stack < 0 ? null : `${role}:${stack}`}];
        });
      });
      const table = root.querySelector(".play-table");
      const trick = table?.querySelector<HTMLElement>(".trick-zone");
      if (!table || !trick) throw new Error("synthetic clip table or trick zone is missing");
      const trickState = {
        clipOverflow: getComputedStyle(table).overflow,
        playProgress: Number(trick.dataset.playProgress),
        collectionProgress: Number(trick.dataset.collectionProgress),
        cardIds: Array.from(trick.querySelectorAll<HTMLElement>(".played.card"), card => card.dataset.cardId),
        cardCodes: Array.from(trick.querySelectorAll<HTMLElement>(".played.card"), card => card.dataset.cardCode),
        completedPlayCount: Number(trick.dataset.completedPlayCount),
      };
      const notice = root.querySelector<HTMLElement>(".rhead.research-notice");
      const icon = notice?.querySelector(".rhead-icon");
      const sentence = notice?.querySelector(".notice-sentence");
      if (!notice || !icon || !sentence) throw new Error("synthetic clip notice is unmeasured");
      const bandStyle = getComputedStyle(notice);
      const textStyle = getComputedStyle(sentence);
      const textRange = document.createRange();
      textRange.selectNodeContents(sentence);
      setNoticeText(JSON.stringify({
        availablePx: notice.clientWidth - parseFloat(bandStyle.paddingLeft) - parseFloat(bandStyle.paddingRight)
          - icon.getBoundingClientRect().width * scaleX - parseFloat(bandStyle.columnGap),
        widthPx: textRange.getBoundingClientRect().width * scaleX,
        fontPx: parseFloat(textStyle.fontSize),
        whiteSpace: textStyle.whiteSpace,
      }));
      setSafeAreaGeometry(JSON.stringify({bounds, essential, trickState, seatElements, sideNameLines, pairedRoles}));
    };
    void capture().catch(cancelRender);
  }, [frame, width, height]);
  React.useLayoutEffect(() => {
    if (safeAreaGeometry !== null) continueRender(captureHandle);
  }, [safeAreaGeometry, captureHandle]);
  return <>
    <ProfessionalDecisionClip {...props} />
    {pulse > 0 && <style>{`.decision-prompt { top: calc(var(--prompt-top) + ${pulse} * (var(--safe-top) + 12px - var(--prompt-top))); }`}</style>}
    {countdown !== null && <Artifact filename="countdown.txt" content={countdown} />}
    {noticeText !== null && <Artifact filename="notice-text.json" content={noticeText} />}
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
