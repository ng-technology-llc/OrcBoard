import { readFileSync, existsSync, readdirSync } from 'node:fs';
import { resolve, dirname, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import Ajv2020 from 'ajv/dist/2020.js';
import type { AnySchema, ErrorObject, ValidateFunction } from 'ajv/dist/2020.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

function findRepoRoot(): string {
  let cur = __dirname;
  while (cur !== dirname(cur)) {
    if (existsSync(join(cur, 'docs/contract/schemas'))) return cur;
    cur = dirname(cur);
  }
  return resolve(__dirname, '../../..');
}

export const REPO_ROOT = findRepoRoot();
const SCHEMA_DIR = join(REPO_ROOT, 'docs/contract/schemas');
export const SCENES_DIR = join(REPO_ROOT, 'ui/acceptance/scenes');
export const schemaAliasMap = new Map<string, string>();

/**
 * 严格模式开关：默认开，只有显式 E2E_STRICT=0 才关（本机和 CI 一个默认，不靠 ci.yml 另设）。
 * 开着时假后台不再放过没登记的请求、不合 schema 的请求体、多余字段和缺 schema 的情况。
 * 登记在 ui/e2e/strict-baseline.txt 里的用例文件照旧宽松，见 strict-state.ts 的 strictForCurrentTest。
 */
export function strictEnabled(): boolean {
  return process.env.E2E_STRICT !== '0';
}

const SCHEMA_MAP_KEYS = new Set(['properties', 'patternProperties', '$defs', 'definitions', 'dependentSchemas']);
const SCHEMA_VALUE_KEYS = new Set([
  'items',
  'additionalProperties',
  'unevaluatedProperties',
  'not',
  'if',
  'then',
  'else',
  'contains',
  'propertyNames',
  'additionalItems',
  'unevaluatedItems',
]);
const SCHEMA_BRANCH_KEYS = new Set(['allOf', 'anyOf', 'oneOf', 'if', 'then', 'else', 'not']);
const SCHEMA_ARRAY_KEYS = new Set(['allOf', 'anyOf', 'oneOf', 'prefixItems']);

export function isPlainObject(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null && !Array.isArray(val);
}

function declaresObjectType(node: Record<string, unknown>): boolean {
  const t = node.type;
  return t === 'object' || (Array.isArray(t) && t.includes('object'));
}

/**
 * 严格模式用：复制 schema，给每个声明了 properties 的对象加 unevaluatedProperties: false，
 * 这样数据里出现 schema 没声明的字段就不合格。只作用于测试里用的副本，契约 schema 文件不改。
 * allOf/if/then/else/not 的分支里不加（分支看不到父级声明的字段，加了会误报），由父级管。
 * anyOf/oneOf 的分支：父级自己声明了 properties 的（conclusion、issue、roles）同样不加，由父级的
 * unevaluatedProperties 管；父级不声明 properties 的（工人行、简报选项、终端 turns/chat 等），
 * 分支就是完整的对象形状，各自加（#1916，U·四·S1：不加时分支对象里的多余字段一律放行）。
 */
function strictify(node: unknown, inBranch = false): unknown {
  if (Array.isArray(node)) return node.map((n) => strictify(n, inBranch));
  if (!isPlainObject(node)) return node;
  const out: Record<string, unknown> = {};
  for (const [key, val] of Object.entries(node)) {
    if (SCHEMA_MAP_KEYS.has(key) && isPlainObject(val)) {
      const mapped: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(val)) mapped[k] = strictify(v, false);
      out[key] = mapped;
    } else if (SCHEMA_ARRAY_KEYS.has(key) && Array.isArray(val)) {
      const branchOwnsFields = (key === 'anyOf' || key === 'oneOf') && !isPlainObject(node.properties);
      out[key] = val.map((v) => strictify(v, SCHEMA_BRANCH_KEYS.has(key) && !branchOwnsFields));
    } else if (SCHEMA_VALUE_KEYS.has(key) && isPlainObject(val)) {
      out[key] = strictify(val, SCHEMA_BRANCH_KEYS.has(key));
    } else {
      out[key] = val;
    }
  }
  if (
    !inBranch &&
    declaresObjectType(node) &&
    isPlainObject(node.properties) &&
    !('additionalProperties' in node) &&
    !('unevaluatedProperties' in node)
  ) {
    out.unevaluatedProperties = false;
  }
  return out;
}

/**
 * 初始化 Ajv 实例，配置 strict: false 并预加载全部 contract schema。
 * strictData 为真时加载的是 strictify 过的副本：数据里多出 schema 没声明的字段就不合格。
 */
export function createContractAjv(opts: { strictData?: boolean } = {}): Ajv2020 {
  const ajv = new Ajv2020({ strict: false, allErrors: true });
  ajv.addFormat('date-time', (val: unknown) => {
    if (typeof val !== 'string' || !val.includes('T')) return false;
    const d = new Date(val);
    return !isNaN(d.getTime()) && (val.endsWith('Z') || /[+-]\d\d:?\d\d$/.test(val));
  });

  function loadDir(dir: string): void {
    if (!existsSync(dir)) return;
    for (const f of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, f.name);
      if (f.isDirectory()) {
        loadDir(full);
      } else if (f.name.endsWith('.json') && f.name !== 'manifest.json') {
        try {
          const parsed: AnySchema & { $id?: string } = JSON.parse(readFileSync(full, 'utf8'));
          const strictCopy = opts.strictData ? strictify(parsed) : parsed;
          const content: AnySchema & { $id?: string } = isPlainObject(strictCopy) ? strictCopy : parsed;
          const rel = relative(SCHEMA_DIR, full).replace(/\\/g, '/');
          const id = content.$id || rel;
          if (content.$id) ajv.addSchema(content);
          else ajv.addSchema(content, rel);
          schemaAliasMap.set(rel, id);
          if (!schemaAliasMap.has(f.name) || !rel.includes('/')) schemaAliasMap.set(f.name, id);
        } catch {
          // ignore invalid json
        }
      }
    }
  }

  loadDir(SCHEMA_DIR);
  return ajv;
}

export const sharedAjv = createContractAjv();
let strictAjvInstance: Ajv2020 | undefined;

/** 严格模式用的 Ajv（多余字段不合格），第一次用到时才建 */
export function getStrictAjv(): Ajv2020 {
  strictAjvInstance ??= createContractAjv({ strictData: true });
  return strictAjvInstance;
}

/** 严格模式的查找：只按完整相对路径（如 endpoints/ci.schema.json）找，不退到别的同名 schema */
export function findExactValidator(key: string, ajv: Ajv2020): ValidateFunction | undefined {
  const id = schemaAliasMap.get(key) ?? key;
  return ajv.getSchema(id);
}

export function findValidator(key: string, ajv: Ajv2020 = sharedAjv): ValidateFunction | undefined {
  if (ajv.getSchema(key)) return ajv.getSchema(key);
  if (schemaAliasMap.has(key)) {
    const id = schemaAliasMap.get(key)!;
    if (ajv.getSchema(id)) return ajv.getSchema(id);
  }
  for (const cand of [
    key,
    key + '.schema.json',
    key + '.json',
    'endpoints/' + key + '.schema.json',
    'actions/' + key + '.schema.json',
    'board/' + key + '.json',
  ]) {
    if (ajv.getSchema(cand)) return ajv.getSchema(cand);
    if (schemaAliasMap.has(cand)) {
      const id = schemaAliasMap.get(cand)!;
      if (ajv.getSchema(id)) return ajv.getSchema(id);
    }
  }
  return undefined;
}

export function describeErrors(errors: ErrorObject[] | null | undefined): { extra: boolean; text: string } {
  const list = errors ?? [];
  const extra = list.some((e) => e.keyword === 'unevaluatedProperties');
  const parts = list.slice(0, 5).map((e) => {
    if (e.keyword === 'unevaluatedProperties' && 'unevaluatedProperty' in e.params) {
      return `字段多余 "${e.instancePath}/${String(e.params.unevaluatedProperty)}"`;
    }
    if (e.keyword === 'required' && 'missingProperty' in e.params) {
      return `缺字段 "${e.instancePath}/${String(e.params.missingProperty)}"`;
    }
    return `字段 "${e.instancePath || 'root'}" ${e.message ?? '不符合 schema 规范'}`;
  });
  if (list.length > parts.length) parts.push(`……另有 ${list.length - parts.length} 处`);
  return { extra, text: parts.join('；') };
}

/** 严格模式下记下来的违规类别，写进「严格模式失败清单」时用 */
export type StrictKind = '没登记的接口' | '请求体不合' | '字段多余' | 'schema 缺' | '数据不合' | '死路由';

export interface SchemaProblem {
  kind: StrictKind;
  detail: string;
}

/**
 * 严格校验：找不到 schema、字段多余、不合格式都返回问题；通过返回 null。
 * 目标是 `endpoints/x.schema.json` 这类完整相对路径，也可以带 `#/$defs/body` 之类的片段。
 */
export function checkStrict(schemaKey: string, data: unknown): SchemaProblem | null {
  const ajv = getStrictAjv();
  const [file = schemaKey, fragment] = schemaKey.split('#');
  let validate: ValidateFunction | undefined;
  if (fragment !== undefined) {
    const id = schemaAliasMap.get(file);
    validate = id ? ajv.getSchema(`${id}#${fragment}`) : undefined;
  } else {
    validate = findExactValidator(file, ajv);
  }
  if (!validate) return { kind: 'schema 缺', detail: `找不到 schema "${schemaKey}"` };
  if (validate(data)) return null;
  const { extra, text } = describeErrors(validate.errors);
  return { kind: extra ? '字段多余' : '数据不合', detail: `${schemaKey} ${text}` };
}

/**
 * 严格校验，逐条返回问题（每个多余字段、每个缺字段各一条，最多 40 条），好让失败清单列全。
 */
export function checkStrictAll(schemaKey: string, data: unknown): SchemaProblem[] {
  const head = checkStrict(schemaKey, data);
  if (!head) return [];
  if (head.kind === 'schema 缺') return [head];
  const ajv = getStrictAjv();
  const validate = findExactValidator(schemaKey, ajv);
  validate?.(data);
  const errors = validate?.errors ?? [];
  const out: SchemaProblem[] = errors.slice(0, 40).map((e) => {
    const one = describeErrors([e]);
    return { kind: one.extra ? '字段多余' : '数据不合', detail: `${schemaKey} ${one.text}` };
  });
  return out.length > 0 ? out : [head];
}

/**
 * 校验数据是否符合目标 schema。如果不符合，抛出带详细字段路径的错误。
 * strict 为真时：找不到 schema 也算失败，数据里多出 schema 没声明的字段也算失败。
 */
export function validateSchema(
  schemaKey: string,
  data: unknown,
  ajv: Ajv2020 = sharedAjv,
  strict: boolean = false,
): void {
  if (strict) {
    const problem = checkStrict(schemaKey, data);
    if (problem) throw new Error(`假数据不合格式[${problem.kind}]: ${problem.detail}`);
    return;
  }
  const validate = findValidator(schemaKey, ajv);
  if (!validate) return;

  const valid = validate(data);
  if (!valid) {
    const err = validate.errors?.[0];
    let missingProp = '';
    if (err?.params && typeof err.params === 'object' && 'missingProperty' in err.params) {
      const p = err.params.missingProperty;
      if (typeof p === 'string') missingProp = p;
    }
    const field = err?.instancePath || missingProp || err?.schemaPath || 'root';
    const msg = err?.message || '不符合 schema 规范';
    throw new Error(`假数据不合格式: 字段 "${field}" ${msg}`);
  }
}
