export const fixtureHash = 'a'.repeat(64);
export const fixtureTime = '2026-01-01T00:00:00Z';

export function researchRunIdentity(runCode: string, recipeCode: string) {
  return {runCode, recipeCode, runHash: fixtureHash, recipeHash: fixtureHash, createdAt: fixtureTime};
}

export function renderBatchIdentity() {
  return {
    tenantId: 'synthetic', kind: 'render_batch_v1', priority: 0, progress: 0,
    attempts: 0, maxAttempts: 1, cancelRequested: false, createdAt: fixtureTime, updatedAt: fixtureTime,
  };
}

export function exactResultEvidence() {
  return {
    schemaVersion: 2, classification: 'scenario_v4', disposition: 'qualified',
    qualification: {failures: []}, score: 75, confidence: 1,
    interestingSeats: [], tacticalTags: [], verifiedTacticalTags: [],
    decisionCount: 0, publicProjectionHash: fixtureHash, createdAt: fixtureTime,
    libraryProjection: {
      actingSeats: ['west'], observerSeats: [], projectKinds: [], generationLane: 'ortools',
    },
    scenarioProjection: {
      schemaVersion: 1, scenarioTemplateId: 'SCN-000000000000', origin: 'search', status: 'satisfied',
      decisionKind: 'play', targetTeam: 'west_east', requestedProofMode: 'exact', achievedProofMode: 'exact',
      proofCompletion: 'exact_complete', proofVisibility: 'complete_state', winningRootActionLowerBound: 1,
      projectKinds: [], projectValues: [], projectStates: [], exactStateAvailable: true,
      predicateEvidenceCount: 11, publicProjectionHash: fixtureHash, sha256: fixtureHash,
    },
    proofOutcome: {
      requestedMode: 'exact', achievedMode: 'exact', requestedVisibility: 'complete_state',
      achievedVisibility: 'complete_state', claim: 'winning_root_action_count', targetTeam: 'west_east',
      utility: 'round_win', successThreshold: 1, rootActions: [], winningRootActionLowerBound: 1,
      winningRootActionCount: 1, continuationLines: {complete: true, lineUniverse: 'all_legal'},
      hiddenWorlds: {}, resources: {}, completionStatus: 'exact_complete', claimSatisfied: true,
      identities: {}, sha256: fixtureHash,
    },
  };
}

export function resultPage(items: unknown[], {limit = 50, groups = []}: {limit?: number; groups?: unknown[]} = {}) {
  return {items, total: items.length, offset: 0, limit, hasMore: false, groups};
}

export function recipeFixture(code: string, bundleRevisionId = 'CBR-SYNTHETIC', status = 'published') {
  const identityKinds = ['domain', 'rules', 'convention', 'belief', 'agent', 'analyzer', 'score', 'decisionScore'];
  return {
    schemaVersion: 4, code, sha256: fixtureHash, titleAr: 'وصفة اختبار', status, lifecycleStatus: status,
    configuration: {
      schemaVersion: 1, bundleRevisionId, bundleId: 'synthetic', bundleVersion: '24.0.0',
      semanticBundleHash: fixtureHash, effectiveConfigHash: fixtureHash, effectiveRuntimeConfigHash: fixtureHash,
      snapshotContract: 'EffectiveRuntimeConfigV2', sha256: fixtureHash, componentRevisions: {},
      snapshotArtifact: {
        uri: 'urn:balootx:synthetic', sha256: fixtureHash, bytes: 1,
        mediaType: 'application/vnd.balootx.effective-runtime-config-v2+json',
      },
      identities: Object.fromEntries(identityKinds.map((kind) => [kind, {
        kind, id: 'synthetic', version: '1', sha256: fixtureHash, sourceRevisions: {rules: bundleRevisionId},
      }])),
    },
    scenario: {
      origin: {kind: 'search'}, constraints: {op: 'all', children: []},
      decisionPoint: {kind: 'play'}, outcome: {op: 'all', children: []},
    },
    proof: {
      mode: 'exact', visibility: 'complete_state', claim: 'winning_root_action_count', targetTeam: 'west_east',
      utility: 'round_win', budgetProfile: 'late_game_exact_v1',
    },
    capabilityPlan: {
      valid: true, scenarioHash: fixtureHash, proofHash: fixtureHash, constructionHash: fixtureHash,
      proofPlanHash: fixtureHash, runtimeVerificationHash: fixtureHash, rows: [], diagnostics: [], sha256: fixtureHash,
    },
    qualification: {}, resources: {}, diversity: {}, renderPolicy: {mode: 'disabled', videoCount: 0},
  };
}

export function legacyRecipeFixture(code: string, schemaVersion: 1 | 2) {
  return {
    code, schemaVersion, titleAr: `قديم V${schemaVersion}`, lifecycleStatus: 'draft', sha256: fixtureHash,
    output: {kind: 'laffa', resultCount: 1}, situation: {},
    profiles: {
      domainHash: fixtureHash, bundleHash: fixtureHash, rulesHash: fixtureHash, conventionHash: fixtureHash,
      agentRelease: 'synthetic', analysisProfileHash: fixtureHash, scoreProfileHash: fixtureHash,
    },
  };
}
