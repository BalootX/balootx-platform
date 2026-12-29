import React from "react";
import {Artifact, cancelRender, Composition, continueRender, delayRender, getInputProps, registerRoot, useCurrentFrame} from "remotion";
import {visibleBounds} from "../src/layout-geometry";
import {ProfessionalDecisionClip} from "../src/professional-decision-clip";

type FixtureProps = React.ComponentProps<typeof ProfessionalDecisionClip> & {
  overlapFrame?: number;
  tailOverlapFrame?: number;
};

type Box = Pick<DOMRectReadOnly, "left" | "top" | "right" | "bottom">;

function trayCardIndex(card: HTMLImageElement, box: DOMRectReadOnly): Box {
  // Union of the upper-left rank and suit viewports in the Goodall face SVGs.
  // The PNG is centered within the card's object-fit: contain box.
  const scale = Math.min(box.width / card.naturalWidth, box.height / card.naturalHeight);
  const width = card.naturalWidth * scale;
  const height = card.naturalHeight * scale;
  const left = box.left + (box.width - width) / 2;
  const top = box.top + (box.height - height) / 2;
  return {left: left + width * 5.6 / 240, right: left + width * 37.6 / 240,
    top: top + height * 12 / 336, bottom: top + height * 75.769 / 336};
}

function clippedRoleBounds(root: Element, elements: Element[]) {
  const members = elements.map(element => [element, ...Array.from(element.querySelectorAll("*"))]
    .filter(node => visibleBounds(node, root, false).visible));
  const pending = new Set(members.flat());
  const result = new Map<Element, Box>();
  if (!pending.size) return Promise.resolve(result);
  return new Promise<Map<Element, Box>>(resolve => {
    const visible = new Map<Element, DOMRectReadOnly>();
    // Chromium applies the overflow, clip-path and SVG viewport clips along each
    // descendant's ancestor chain before we take the union of what remains.
    const observer = new IntersectionObserver(entries => {
      for (const {target, intersectionRect} of entries) {
        if (intersectionRect.width > 0 && intersectionRect.height > 0) visible.set(target, intersectionRect);
        pending.delete(target);
      }
      if (pending.size) return;
      observer.disconnect();
      elements.forEach((element, index) => {
        const rects = members[index].flatMap(node => visible.has(node) ? [visible.get(node)!] : []);
        if (!rects.length) return;
        result.set(element, {
          left: Math.min(...rects.map(rect => rect.left)), top: Math.min(...rects.map(rect => rect.top)),
          right: Math.max(...rects.map(rect => rect.right)), bottom: Math.max(...rects.map(rect => rect.bottom)),
        });
      });
      resolve(result);
    }, {root});
    pending.forEach(target => observer.observe(target));
  });
}

const SyntheticDecisionClip = ({overlapFrame, tailOverlapFrame, ...props}: FixtureProps) => {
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
      const normalize = ({left, top, right, bottom}: Box) =>
        ({left: (left - canvas.left) * scaleX, top: (top - canvas.top) * scaleY,
          right: (right - canvas.left) * scaleX, bottom: (bottom - canvas.top) * scaleY});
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
          const side = element.closest(".row-west, .row-east, .replay-calls-west, .replay-calls-east");
          const seat = side?.matches(".row-west, .replay-calls-west") ? "west" : side ? "east" : null;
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
        outcomeLedger: [".outcome-card.ledger"],
      } as const;
      const pairs = Object.entries(pairSelectors).map(([role, [selector, stackSelector]]) =>
        ({role, elements: Array.from(root.querySelectorAll(selector)), stackSelector}));
      const trayCards = Array.from(root.querySelectorAll(".tray-card"));
      const callTails = Array.from(root.querySelectorAll(".call > .call-tail"));
      const clipped = await clippedRoleBounds(root, [...pairs.flatMap(({elements}) => elements), ...trayCards, ...callTails]);
      const pairedRoles = pairs.flatMap(({role, elements, stackSelector}) => {
        const stacks = stackSelector ? Array.from(root.querySelectorAll(stackSelector)) : [];
        return elements.flatMap((element, index) => {
          const rect = clipped.get(element);
          if (!rect) return [];
          const placement = (role === "roleBadge" ? element.parentElement : element)?.getAttribute("class")
            ?.match(/(?:call-at|tray-at|tags)-(north|west|south|east)/);
          const seatClass = element.closest(".seat-row, .fan")?.getAttribute("class")
            ?.match(/(?:row|backs)-(north|west|south|east)/);
          const seat = placement?.[1] ?? seatClass?.[1];
          const stack = stackSelector ? stacks.indexOf(element.closest(stackSelector)!) : -1;
          const tail = element.querySelector(":scope > .call-tail");
          const tailRect = tail && clipped.get(tail);
          return [{...normalize(rect), visible: true, id: `${role}:${index}`, role, seat,
            classes: element.getAttribute("class"),
            projectAnnouncement: element.classList.contains("call-proj"),
            balootCall: element.classList.contains("call-baloot"),
            setupCall: element.classList.contains("call-setup"),
            callBody: role === "announcement" ? normalize(element.getBoundingClientRect()) : undefined,
            callTail: tailRect ? normalize(tailRect) : undefined,
            stack: stack < 0 ? null : `${role}:${stack}`}];
        });
      });
      const projectTrays = Array.from(root.querySelectorAll(".ptray"), tray => {
        const groups = Array.from(tray.querySelectorAll(".ptray-group"), group => {
          const label = group.querySelector(".ptray-label")!;
          const labelBounds = visibleBounds(label, root, false);
          const cards = Array.from(group.querySelectorAll<HTMLImageElement>(".tray-card"), (card, index) => {
            const box = card.getBoundingClientRect();
            const visibleBox = clipped.get(card);
            const style = getComputedStyle(card);
            return {...normalize(box), code: card.dataset.smallCardCode, index,
              corner: normalize(trayCardIndex(card, box)),
              visibleBox: visibleBox && normalize(visibleBox),
              zIndex: Number(style.zIndex) || 0, order: Number(style.order)};
          });
          // Flex items with equal stacking levels paint in order-modified DOM order.
          const paintOrder = [...cards].sort((a, b) => a.zIndex - b.zIndex || a.order - b.order || a.index - b.index);
          return {
            ...normalize(group.getBoundingClientRect()),
            label: label.textContent,
            labelBounds: labelBounds.visible && normalize(labelBounds),
            cards: cards.map(card => ({...card, paintRank: paintOrder.indexOf(card)})),
          };
        });
        const laneWidth = tray.parentElement!.getBoundingClientRect().width * scaleX;
        const style = getComputedStyle(tray);
        const chrome = parseFloat(style.paddingLeft) + parseFloat(style.paddingRight)
          + parseFloat(style.borderLeftWidth) + parseFloat(style.borderRightWidth);
        return {
          ...normalize(tray.getBoundingClientRect()), groups,
          seat: tray.getAttribute("class")?.match(/tray-at-(north|west|south|east)/)?.[1],
          visible: clipped.has(tray),
          availableWidth: laneWidth - chrome,
          groupGap: parseFloat(style.columnGap),
          cardGap: parseFloat(style.getPropertyValue("--tray-card-gap")),
          preferredCardWidth: parseFloat(style.getPropertyValue("--tray-card-width")),
          preferredCardHeight: parseFloat(style.getPropertyValue("--tray-card-height")),
        };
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
      setSafeAreaGeometry(JSON.stringify({bounds, essential, trickState, seatElements, sideNameLines, pairedRoles, projectTrays}));
    };
    void capture().catch(cancelRender);
  }, [frame, width, height]);
  React.useLayoutEffect(() => {
    if (safeAreaGeometry !== null) continueRender(captureHandle);
  }, [safeAreaGeometry, captureHandle]);
  return <>
    <ProfessionalDecisionClip {...props} />
    {pulse > 0 && <style>{`.decision-prompt { top: calc(var(--prompt-top) + ${pulse} * (var(--safe-top) + 12px - var(--prompt-top))); }`}</style>}
    {frame === tailOverlapFrame && <style>{`
      .call-at-north.call-setup > .call-tail { translate: calc(-1 * var(--call-tail-gap)) 0; }
    `}</style>}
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
