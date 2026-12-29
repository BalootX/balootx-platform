export function canUseFastStill({table, singleStill, stillsOnly, layoutOnly, playbackEvidence}) {
  return !table && singleStill && stillsOnly && !layoutOnly && !playbackEvidence;
}
