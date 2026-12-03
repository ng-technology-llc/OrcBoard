#!/usr/bin/env node
import { readFileSync, existsSync, readdirSync } from 'node:fs';
import { resolve, dirname, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import ts from 'typescript';

const __dirname = dirname(fileURLToPath(import.meta.url));
export const DEFAULT_UI_DIR = resolve(__dirname, '..');

/**
 * 递归收集目录下的所有 .ts / .tsx 文件
 */
function walkTsFiles(dir) {
  if (!existsSync(dir)) return [];
  const entries = readdirSync(dir, { withFileTypes: true });
  const files = [];
  for (const entry of entries) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...walkTsFiles(full));
    } else if (entry.isFile() && (entry.name.endsWith('.ts') || entry.name.endsWith('.tsx'))) {
      files.push(full);
    }
  }
  return files;
}

/**
 * 从 ids.ts 中解析出所有合法的 id 集合
 */
export function parseIdsFromIdsFile(idsFilePath) {
  if (!existsSync(idsFilePath)) {
    return { screenIds: new Set(), overlayIds: new Set(), allIds: new Set(), duplicateIds: [] };
  }
  const content = readFileSync(idsFilePath, 'utf8');
  const sourceFile = ts.createSourceFile(idsFilePath, content, ts.ScriptTarget.Latest, true);

  const screenIds = [];
  const overlayIds = [];
  const allLiteralIds = [];

  function visit(node) {
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name)) {
      const varName = node.name.text;
      if (varName === 'SCREEN_IDS' || varName === 'OVERLAY_IDS') {
        const targetList = varName === 'SCREEN_IDS' ? screenIds : overlayIds;
        if (node.initializer && ts.isArrayLiteralExpression(node.initializer)) {
          for (const elem of node.initializer.elements) {
            if (ts.isStringLiteral(elem)) {
              targetList.push(elem.text);
              allLiteralIds.push(elem.text);
            }
          }
        } else if (
          node.initializer &&
          ts.isAsExpression(node.initializer) &&
          ts.isArrayLiteralExpression(node.initializer.expression)
        ) {
          for (const elem of node.initializer.expression.elements) {
            if (ts.isStringLiteral(elem)) {
              targetList.push(elem.text);
              allLiteralIds.push(elem.text);
            }
          }
        }
      }
    }

    if (ts.isTypeAliasDeclaration(node)) {
      const typeName = node.name.text;
      if (typeName === 'ScreenId' || typeName === 'OverlayId') {
        const targetList = typeName === 'ScreenId' ? screenIds : overlayIds;
        if (ts.isUnionTypeNode(node.type)) {
          for (const typeElem of node.type.types) {
            if (ts.isLiteralTypeNode(typeElem) && ts.isStringLiteral(typeElem.literal)) {
              targetList.push(typeElem.literal.text);
              allLiteralIds.push(typeElem.literal.text);
            }
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(sourceFile);

  const seen = new Set();
  const duplicateIds = [];
  for (const id of allLiteralIds) {
    if (seen.has(id)) {
      if (!duplicateIds.includes(id)) {
        duplicateIds.push(id);
      }
    }
    seen.add(id);
  }

  return {
    screenIds: new Set(screenIds),
    overlayIds: new Set(overlayIds),
    allIds: new Set([...screenIds, ...overlayIds]),
    duplicateIds,
  };
}

/**
 * 规则 ①：每个 screens/、overlays/ 下的目录名都在 ids.ts 里（workbench-probe 除外）
 */
export function checkRule1DirsInIds(uiDir, idsInfo) {
  const errors = [];
  const screensDir = join(uiDir, 'src/screens');
  const overlaysDir = join(uiDir, 'src/overlays');

  if (existsSync(screensDir)) {
    const screenDirs = readdirSync(screensDir, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .map((d) => d.name);

    for (const name of screenDirs) {
      if (name === 'workbench-probe') continue;
      if (!idsInfo.allIds.has(name)) {
        errors.push(`[rule-1] screens/${name} 目录名未在 ids.ts 中登记`);
      }
    }
  }

  if (existsSync(overlaysDir)) {
    const overlayDirs = readdirSync(overlaysDir, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .map((d) => d.name);

    for (const name of overlayDirs) {
      if (!idsInfo.allIds.has(name)) {
        errors.push(`[rule-1] overlays/${name} 目录名未在 ids.ts 中登记`);
      }
    }
  }

  return errors;
}

/**
 * 规则 ②：id 不重复
 */
export function checkRule2NoDuplicateIds(uiDir, idsInfo) {
  const errors = [];
  if (idsInfo.duplicateIds && idsInfo.duplicateIds.length > 0) {
    for (const dup of idsInfo.duplicateIds) {
      errors.push(`[rule-2] ids.ts 出现重复的 ID: ${dup}`);
    }
  }

  const screensDir = join(uiDir, 'src/screens');
  const overlaysDir = join(uiDir, 'src/overlays');
  const seenDirNames = new Set();

  if (existsSync(screensDir)) {
    const screenDirs = readdirSync(screensDir, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .map((d) => d.name);
    for (const name of screenDirs) {
      seenDirNames.add(name);
    }
  }

  if (existsSync(overlaysDir)) {
    const overlayDirs = readdirSync(overlaysDir, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .map((d) => d.name);
    for (const name of overlayDirs) {
      if (seenDirNames.has(name)) {
        errors.push(`[rule-2] screens 与 overlays 存在同名目录 ID: ${name}`);
      }
      seenDirNames.add(name);
    }
  }

  return errors;
}

/**
 * 测试 screen 的 match 是否命中给定路径。match 求值或调用出错时直接抛出，由调用方报错，不当成「没命中」或「命中」
 */
function testScreenMatch(screen, path) {
  if (!screen || !screen.match) return false;
  const res = screen.match(path);
  if (typeof res === 'boolean') return res;
  if (res && typeof res === 'object') return Boolean(res.matched);
  return Boolean(res);
}

/**
 * 占位对象：沙箱里未知的导入（第三方包等）求值时返回它，调用它仍得到占位对象
 */
function createDummyProxy() {
  const dummy = () => createDummyProxy();
  return new Proxy(dummy, {
    get: (target, prop) => {
      if (prop === '__esModule') return true;
      if (prop === 'default') return createDummyProxy();
      if (prop === Symbol.toPrimitive) return () => '';
      if (prop === 'toString' || prop === 'valueOf') return () => '';
      return createDummyProxy();
    },
    apply: () => createDummyProxy(),
  });
}

/**
 * 求值失败的相对导入：读取属性仍不报错，但一调用就抛出原因，避免求不出来的 match 被当成命中
 */
function createUnloadableProxy(reason) {
  const fail = () => {
    throw new Error(reason);
  };
  const make = () =>
    new Proxy(fail, {
      get: () => make(),
      apply: fail,
    });
  return make();
}

const SCRIPT_EXTENSIONS = ['.ts', '.tsx'];

/**
 * 解析相对导入对应的源文件（`./route` → `route.ts` / `route.tsx` / `route/index.ts`），找不到返回 null
 */
function resolveRelativeScriptModule(fromFile, specifier) {
  const base = resolve(dirname(fromFile), specifier);
  const candidates = [
    ...SCRIPT_EXTENSIONS.map((ext) => `${base}${ext}`),
    ...SCRIPT_EXTENSIONS.map((ext) => join(base, `index${ext}`)),
  ];
  return candidates.find((p) => existsSync(p)) ?? null;
}

/**
 * 沙箱里的 require：`define` 相关导入用桩；相对导入真正求值对应的源文件（如 `./route`），
 * 这样 match 调用的辅助函数才是真的；其余导入用占位对象
 */
function makeRequire(fromFile, cache) {
  return (id) => {
    if (typeof id === 'string' && id.includes('define')) {
      return {
        defineScreen: (d) => d,
        defineOverlay: (d) => d,
        defineCard: (d) => d,
        defineAction: (d) => d,
        defineFallbackMatch: (fn) => ({ test: fn, isFallback: true, priority: -1000 }),
        linkTo: () => '',
        openOverlay: () => ({}),
      };
    }
    if (typeof id === 'string' && id.startsWith('.')) {
      return requireRelativeModule(fromFile, id, cache);
    }
    return createDummyProxy();
  };
}

/**
 * 在沙箱里求值一个相对导入的源文件，结果按文件路径缓存
 */
function requireRelativeModule(fromFile, specifier, cache) {
  const target = resolveRelativeScriptModule(fromFile, specifier);
  if (!target) {
    return createUnloadableProxy(`找不到相对导入 ${specifier}`);
  }
  if (cache.has(target)) return cache.get(target).exports;

  const mod = { exports: {} };
  cache.set(target, mod);
  try {
    const transpiled = ts.transpileModule(readFileSync(target, 'utf8'), {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
      },
    });
    vm.runInNewContext(transpiled.outputText, {
      exports: mod.exports,
      module: mod,
      require: makeRequire(target, cache),
      console,
      RegExp,
      URL,
      URLSearchParams,
      String,
      Number,
      Boolean,
      Array,
      Object,
      Set,
      Map,
      Date,
      Math,
      parseInt,
      parseFloat,
      isNaN,
      isFinite,
    });
  } catch (err) {
    return createUnloadableProxy(`相对导入 ${specifier} 求值失败：${err.message}`);
  }
  return mod.exports;
}

/**
 * 提取 screens/<id>/index.ts 定义中的 match 和 examples。
 * match 求值不了时 matchError 写明原因，match 为 null。
 */
export function extractScreenConfig(filePath) {
  const content = readFileSync(filePath, 'utf8');
  let screenDef = null;
  const moduleCache = new Map();

  try {
    const transpiled = ts.transpileModule(content, {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
      },
    });

    const sandbox = {
      exports: {},
      module: { exports: {} },
      defineScreen: (d) => d,
      defineOverlay: (d) => d,
      defineCard: (d) => d,
      defineAction: (d) => d,
      defineFallbackMatch: (fn) => ({ test: fn, isFallback: true, priority: -1000 }),
      require: makeRequire(filePath, moduleCache),
      console,
      RegExp,
      URL,
      URLSearchParams,
      String,
      Number,
      Boolean,
      Array,
      Object,
      Set,
      Map,
      Date,
      Math,
      parseInt,
      parseFloat,
      isNaN,
      isFinite,
    };

    vm.runInNewContext(transpiled.outputText, sandbox);
    const candidate = sandbox.exports.default || sandbox.module.exports.default || sandbox.exports.screen;
    if (candidate && typeof candidate === 'object') {
      screenDef = candidate;
    }
    if (!screenDef && typeof sandbox.exports.match === 'function') {
      screenDef = { match: sandbox.exports.match, examples: sandbox.exports.examples || [] };
    }
  } catch {
    // VM 执行失败时回退到 AST 分析
  }

  const sourceFile = ts.createSourceFile(filePath, content, ts.ScriptTarget.Latest, true);
  let astExamples = [];
  let astIsFallback = false;
  let astMatchNode = null;

  function visit(node) {
    if (ts.isCallExpression(node)) {
      const expr = node.expression;
      const isDefineScreen =
        (ts.isIdentifier(expr) && expr.text === 'defineScreen') ||
        (ts.isPropertyAccessExpression(expr) && expr.name.text === 'defineScreen');

      if (isDefineScreen && node.arguments.length > 0) {
        const arg = node.arguments[0];
        if (arg && ts.isObjectLiteralExpression(arg)) {
          for (const prop of arg.properties) {
            if (ts.isPropertyAssignment(prop) && ts.isIdentifier(prop.name)) {
              if (prop.name.text === 'examples' && ts.isArrayLiteralExpression(prop.initializer)) {
                astExamples = prop.initializer.elements
                  .filter((e) => ts.isStringLiteral(e))
                  .map((e) => e.text);
              }
              if (prop.name.text === 'match') {
                astMatchNode = prop.initializer;
                if (ts.isCallExpression(prop.initializer)) {
                  const callText = prop.initializer.expression.getText(sourceFile);
                  if (callText.includes('defineFallbackMatch')) {
                    astIsFallback = true;
                  }
                } else if (ts.isObjectLiteralExpression(prop.initializer)) {
                  for (const p of prop.initializer.properties) {
                    if (
                      ts.isPropertyAssignment(p) &&
                      ts.isIdentifier(p.name) &&
                      p.name.text === 'isFallback' &&
                      p.initializer.kind === ts.SyntaxKind.TrueKeyword
                    ) {
                      astIsFallback = true;
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(sourceFile);

  const rawExamples =
    screenDef && Array.isArray(screenDef.examples) && screenDef.examples.length > 0
      ? screenDef.examples
      : astExamples;
  const examples = Array.isArray(rawExamples) ? [...rawExamples] : [];

  const isFallback = Boolean(
    (screenDef &&
      (screenDef.isFallback ||
        (typeof screenDef.match === 'object' && screenDef.match?.isFallback))) ||
      astIsFallback,
  );

  let matchFn = null;
  if (screenDef && screenDef.match) {
    matchFn =
      typeof screenDef.match === 'function'
        ? screenDef.match
        : typeof screenDef.match.test === 'function'
          ? screenDef.match.test
          : null;
  }

  let matchEvalError = null;
  if (!matchFn && astMatchNode) {
    try {
      const matchText = astMatchNode.getText(sourceFile);
      const transpiledMatch = ts.transpileModule(`exports.match = (${matchText});`, {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
      });
      const fallbackSandbox = {
        exports: {},
        module: { exports: {} },
        defineFallbackMatch: (fn) => ({ test: fn, isFallback: true, priority: -1000 }),
        console,
        RegExp,
        URL,
        URLSearchParams,
      };
      vm.runInNewContext(transpiledMatch.outputText, fallbackSandbox);
      const evaluated = fallbackSandbox.exports.match || fallbackSandbox.module.exports.match;
      if (typeof evaluated === 'function') {
        matchFn = evaluated;
      } else if (evaluated && typeof evaluated.test === 'function') {
        matchFn = evaluated.test;
      }
    } catch (err) {
      matchEvalError = err.message;
    }
  }

  // 有 match 却求值不出函数：不能当成「没命中」，要让规则报错
  const matchError =
    !matchFn && astMatchNode && !isFallback
      ? `无法在检查中求值 match：${matchEvalError ?? '结果不是函数'}`
      : null;

  return {
    examples,
    isFallback,
    match: matchFn,
    matchError,
    content,
  };
}

/**
 * 规则 ③：两条 match 不同时命中对方的样例地址
 */
export function checkRule3MatchesNotConflict(uiDir) {
  const errors = [];
  const screensDir = join(uiDir, 'src/screens');
  if (!existsSync(screensDir)) return errors;

  const screenDirs = readdirSync(screensDir, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => d.name);

  const screens = [];
  for (const dir of screenDirs) {
    const indexPath = join(screensDir, dir, 'index.ts');
    if (!existsSync(indexPath)) continue;
    const config = extractScreenConfig(indexPath);
    screens.push({ id: dir, path: indexPath, ...config });
  }

  // match 求值不出来的画面：明确报错，不拿它的结果去判断命中
  for (const s of screens) {
    if (s.matchError) {
      errors.push(`[rule-3] 画面 ${s.id} 的 match 无法判断是否命中样例地址：${s.matchError}`);
    }
  }

  // 对两两 screen 进行冲突比对
  for (let i = 0; i < screens.length; i++) {
    for (let j = i + 1; j < screens.length; j++) {
      const a = screens[i];
      const b = screens[j];
      if (a.isFallback || b.isFallback) continue;

      // 检查 a 和 b 是否声明了完全相同的样例地址
      const aExamples = new Set(a.examples);
      const bExamples = new Set(b.examples);
      const commonExamples = b.examples.filter((ex) => aExamples.has(ex));
      if (commonExamples.length > 0) {
        errors.push(
          `[rule-3] 画面 ${a.id} 与 ${b.id} 存在相同的样例地址冲突: ${commonExamples.join(', ')}`,
        );
      }

      // 检查 a 的 match 是否命中 b 的样例地址
      for (const ex of b.examples) {
        if (!aExamples.has(ex) && matchHits(a, ex, errors)) {
          errors.push(
            `[rule-3] 画面 ${a.id} 的 match 命中了画面 ${b.id} 的样例地址: ${ex}`,
          );
        }
      }

      // 检查 b 的 match 是否命中 a 的样例地址
      for (const ex of a.examples) {
        if (!bExamples.has(ex) && matchHits(b, ex, errors)) {
          errors.push(
            `[rule-3] 画面 ${b.id} 的 match 命中了画面 ${a.id} 的样例地址: ${ex}`,
          );
        }
      }
    }
  }

  return [...new Set(errors)];
}

/**
 * 调用画面的 match 判断是否命中；调用本身出错时记一条错误并按「不命中」计，错误不被吞掉
 */
function matchHits(screen, path, errors) {
  try {
    return testScreenMatch(screen, path);
  } catch (err) {
    errors.push(
      `[rule-3] 画面 ${screen.id} 的 match 调用失败，无法判断样例地址 ${path} 是否命中：${err.message}`,
    );
    return false;
  }
}

/**
 * 判断是否属于 React 包及其子路径
 */
function isReactPackage(pkg) {
  return (
    pkg === 'react' ||
    pkg.startsWith('react/') ||
    pkg === 'react-dom' ||
    pkg.startsWith('react-dom/') ||
    pkg === 'react-router' ||
    pkg.startsWith('react-router/')
  );
}

/**
 * 遍历收集文件内的所有导入、导出、动态导入说明符
 */
function collectFileModuleReferences(filePath, content) {
  const sourceFile = ts.createSourceFile(filePath, content, ts.ScriptTarget.Latest, true);
  const references = [];

  function visit(node) {
    if (ts.isImportDeclaration(node)) {
      if (node.moduleSpecifier && ts.isStringLiteral(node.moduleSpecifier)) {
        const specifier = node.moduleSpecifier.text;
        let isTypeOnly = Boolean(node.importClause?.isTypeOnly);
        if (!isTypeOnly && node.importClause?.namedBindings && ts.isNamedImports(node.importClause.namedBindings)) {
          const elements = node.importClause.namedBindings.elements;
          if (elements.length > 0 && elements.every((elem) => elem.isTypeOnly) && !node.importClause.name) {
            isTypeOnly = true;
          }
        }
        references.push({ type: 'import', specifier, isTypeOnly });
      }
    } else if (ts.isExportDeclaration(node)) {
      if (node.moduleSpecifier && ts.isStringLiteral(node.moduleSpecifier)) {
        const specifier = node.moduleSpecifier.text;
        let isTypeOnly = Boolean(node.isTypeOnly);
        if (!isTypeOnly && node.exportClause && ts.isNamedExports(node.exportClause)) {
          const elements = node.exportClause.elements;
          if (elements.length > 0 && elements.every((elem) => elem.isTypeOnly)) {
            isTypeOnly = true;
          }
        }
        references.push({ type: 'export', specifier, isTypeOnly });
      }
    } else if (ts.isCallExpression(node)) {
      if (node.expression.kind === ts.SyntaxKind.ImportKeyword) {
        if (node.arguments.length > 0 && ts.isStringLiteral(node.arguments[0])) {
          references.push({ type: 'dynamic-import', specifier: node.arguments[0].text, isTypeOnly: false });
        }
      }
    } else if (ts.isImportEqualsDeclaration(node)) {
      if (ts.isExternalModuleReference(node.moduleReference) && ts.isStringLiteral(node.moduleReference.expression)) {
        references.push({
          type: 'import-equals',
          specifier: node.moduleReference.expression.text,
          isTypeOnly: Boolean(node.isTypeOnly),
        });
      }
    }

    ts.forEachChild(node, visit);
  }

  visit(sourceFile);
  return references;
}

/**
 * 规则 ④：依赖方向检查
 * 画面不引用别的画面、model/ 不引用 React 和运行时的 api、ui/ 不引用 app/、overlays/ 不引用 screens/、ui/src 不引用 static/；
 * 特别：model/ 里 import type … from '../api/gen/…' 不报错。
 */
export function checkRule4DependencyDirection(uiDir) {
  const errors = [];
  const srcDir = join(uiDir, 'src');
  if (!existsSync(srcDir)) return errors;

  const allFiles = walkTsFiles(srcDir);

  for (const filePath of allFiles) {
    const relFromSrc = relative(srcDir, filePath).replace(/\\/g, '/');
    const content = readFileSync(filePath, 'utf8');
    const references = collectFileModuleReferences(filePath, content);

    for (const ref of references) {
      const { specifier, isTypeOnly } = ref;

      let resolvedAbs = null;
      let resolvedRelFromSrc = null;
      let resolvedRelFromUi = null;

      if (specifier.startsWith('.')) {
        resolvedAbs = resolve(dirname(filePath), specifier).replace(/\\/g, '/');
        resolvedRelFromSrc = relative(srcDir, resolvedAbs).replace(/\\/g, '/');
        resolvedRelFromUi = relative(uiDir, resolvedAbs).replace(/\\/g, '/');
      }

      // a. ui/src 不引用 static/
      const touchesStatic =
        (resolvedRelFromUi && (resolvedRelFromUi === 'static' || resolvedRelFromUi.startsWith('static/'))) ||
        specifier.includes('static/') ||
        specifier.startsWith('../../static');
      if (touchesStatic) {
        errors.push(`[rule-4] ui/src 不允许引用 static/: ${relFromSrc} -> ${specifier}`);
      }

      // b. 画面不引用别的画面 (screens/<A> 不引用 screens/<B>)
      if (relFromSrc.startsWith('screens/')) {
        const currentScreen = relFromSrc.split('/')[1];
        let targetScreen = null;
        if (resolvedRelFromSrc && resolvedRelFromSrc.startsWith('screens/')) {
          targetScreen = resolvedRelFromSrc.split('/')[1];
        } else if (specifier.includes('/screens/') || specifier.startsWith('screens/')) {
          const match = specifier.match(/(?:^|\/)screens\/([^/]+)/);
          if (match) targetScreen = match[1];
        }

        if (targetScreen && targetScreen !== currentScreen) {
          errors.push(
            `[rule-4] 画面不允许引用别的画面: screens/${currentScreen} -> screens/${targetScreen}`,
          );
        }
      }

      // c. model/ 不引用 React 和运行时的 api
      if (relFromSrc.startsWith('model/')) {
        if (isReactPackage(specifier)) {
          errors.push(`[rule-4] model/ 不允许引用 React: ${relFromSrc} -> ${specifier}`);
        }

        const touchesApi =
          (resolvedRelFromSrc && (resolvedRelFromSrc === 'api' || resolvedRelFromSrc.startsWith('api/'))) ||
          specifier.includes('/api') ||
          specifier.startsWith('../api');

        if (touchesApi) {
          if (!isTypeOnly) {
            errors.push(
              `[rule-4] model/ 仅允许 import type 引用 api，禁止运行时引用: ${relFromSrc} -> ${specifier}`,
            );
          }
        }
      }

      // d. ui/ 不引用 app/
      if (relFromSrc.startsWith('ui/')) {
        const touchesApp =
          (resolvedRelFromSrc && (resolvedRelFromSrc === 'app' || resolvedRelFromSrc.startsWith('app/'))) ||
          specifier.includes('/app') ||
          specifier.startsWith('../app');
        if (touchesApp) {
          errors.push(`[rule-4] ui/ 不允许引用 app/: ${relFromSrc} -> ${specifier}`);
        }
      }

      // e. overlays/ 不引用 screens/
      if (relFromSrc.startsWith('overlays/')) {
        const touchesScreens =
          (resolvedRelFromSrc && (resolvedRelFromSrc === 'screens' || resolvedRelFromSrc.startsWith('screens/'))) ||
          specifier.includes('/screens') ||
          specifier.startsWith('../screens');
        if (touchesScreens) {
          errors.push(`[rule-4] overlays/ 不允许引用 screens/: ${relFromSrc} -> ${specifier}`);
        }
      }
    }
  }

  return errors;
}

/**
 * 规则 ⑤：每个画面目录至少有一个检查文件
 */
export function checkRule5ScreensHaveTestFiles(uiDir) {
  const errors = [];
  const screensDir = join(uiDir, 'src/screens');
  if (!existsSync(screensDir)) return errors;

  const screenDirs = readdirSync(screensDir, { withFileTypes: true })
    .filter((d) => d.isDirectory())
    .map((d) => d.name);

  for (const dir of screenDirs) {
    const dirPath = join(screensDir, dir);
    const files = walkTsFiles(dirPath);
    const hasCheckFile = files.some(
      (f) =>
        f.endsWith('.e2e.ts') ||
        f.endsWith('.e2e.tsx') ||
        f.endsWith('.test.ts') ||
        f.endsWith('.test.tsx') ||
        f.endsWith('.spec.ts') ||
        f.endsWith('.spec.tsx'),
    );

    if (!hasCheckFile) {
      errors.push(`[rule-5] 画面目录 screens/${dir} 缺少检查文件 (*.e2e.ts / *.test.ts 等)`);
    }
  }

  return errors;
}

/**
 * 规则 ⑥：每份动作 schema 都有对应的动作文件（带 "x-ui": "pending" 的跳过），动作文件里不出现 fetch(
 */
export function checkRule6ActionsHaveFiles(uiDir, customSchemasDir) {
  const errors = [];
  const schemasDir =
    customSchemasDir ?? resolve(uiDir, '../docs/contract/schemas/actions');
  const actionsDir = join(uiDir, 'src/actions');

  if (existsSync(schemasDir)) {
    const entries = readdirSync(schemasDir, { withFileTypes: true });
    for (const entry of entries) {
      if (!entry.isFile() || !entry.name.endsWith('.schema.json')) continue;
      const fullPath = join(schemasDir, entry.name);
      try {
        const schema = JSON.parse(readFileSync(fullPath, 'utf8'));
        if (schema['x-ui'] === 'pending') continue;
      } catch {
        continue;
      }

      const actionName = entry.name.replace(/\.schema\.json$/, '');
      const actionFile = join(actionsDir, `${actionName}.ts`);
      if (!existsSync(actionFile)) {
        errors.push(
          `[rule-6] 动作 schema ${entry.name} 缺少对应的动作文件: src/actions/${actionName}.ts`,
        );
      }
    }
  }

  if (existsSync(actionsDir)) {
    const actionFiles = readdirSync(actionsDir, { withFileTypes: true });
    for (const entry of actionFiles) {
      if (
        entry.isFile() &&
        entry.name.endsWith('.ts') &&
        !entry.name.endsWith('.d.ts') &&
        !entry.name.endsWith('.test.ts') &&
        !entry.name.endsWith('.spec.ts')
      ) {
        const fullPath = join(actionsDir, entry.name);
        const content = readFileSync(fullPath, 'utf8');
        if (content.includes('fetch(')) {
          errors.push(
            `[rule-6] 动作文件 src/actions/${entry.name} 不允许直接调用 fetch(`,
          );
        }
      }
    }
  }

  return errors;
}

/**
 * 执行所有登记机制检查。规则 ⑤ 不算错误，只在命令行里提示（#2825）：
 * 测试是一个画面一个画面加回来的，加回第一条时其余画面不能变红。
 */
export function checkRegistry(uiDir = DEFAULT_UI_DIR) {
  const idsPath = join(uiDir, 'src/define/ids.ts');
  const idsInfo = parseIdsFromIdsFile(idsPath);

  const errors = [
    ...checkRule1DirsInIds(uiDir, idsInfo),
    ...checkRule2NoDuplicateIds(uiDir, idsInfo),
    ...checkRule3MatchesNotConflict(uiDir),
    ...checkRule4DependencyDirection(uiDir),
    ...checkRule6ActionsHaveFiles(uiDir),
  ];

  return {
    ok: errors.length === 0,
    errors,
  };
}

// CLI 执行入口
if (process.argv[1] && resolve(process.argv[1]) === resolve(fileURLToPath(import.meta.url))) {
  for (const hint of checkRule5ScreensHaveTestFiles(DEFAULT_UI_DIR)) {
    console.log(`check-registry 提示（不算失败）：${hint}`);
  }
  const result = checkRegistry(DEFAULT_UI_DIR);
  if (!result.ok) {
    console.error('check-registry 检查未通过：');
    for (const err of result.errors) {
      console.error(`  - ${err}`);
    }
    process.exit(1);
  }
  console.log('check-registry: 登记与依赖方向检查通过');
}
