interface IdsInfo {
  screenIds: Set<string>;
  overlayIds: Set<string>;
  allIds: Set<string>;
  duplicateIds: string[];
}

interface RegistryCheckResult {
  ok: boolean;
  errors: string[];
}

declare module '*/scripts/check-registry.mjs' {
  export const DEFAULT_UI_DIR: string;
  export function parseIdsFromIdsFile(idsFilePath: string): IdsInfo;
  export function checkRule1DirsInIds(uiDir: string, idsInfo: IdsInfo): string[];
  export function checkRule2NoDuplicateIds(uiDir: string, idsInfo: IdsInfo): string[];
  export function checkRule3MatchesNotConflict(uiDir: string): string[];
  export function checkRule4DependencyDirection(uiDir: string): string[];
  export function checkRule5ScreensHaveTestFiles(uiDir: string): string[];
  export function checkRegistry(uiDir?: string): RegistryCheckResult;
  export function extractScreenConfig(filePath: string): {
    examples: string[];
    isFallback: boolean;
    match: ((path: string) => unknown) | null;
    matchError: string | null;
    content: string;
  };
}
