export const generatedProvenance: Readonly<{package: string; output: string}>;
export function validateGeneratedProvenance(row: unknown): typeof generatedProvenance;
export function generatedSourcePackage(root: string, file: string, source: string): string | undefined;
