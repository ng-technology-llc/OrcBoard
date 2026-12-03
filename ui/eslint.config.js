import path from 'node:path';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import tseslint from 'typescript-eslint';
import noSyntheticDom from './eslint-rules/no-synthetic-dom.mjs';
import noSyncCountAfterAction from './eslint-rules/no-sync-count-after-action.mjs';
import noDirectGoto from './eslint-rules/no-direct-goto.mjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// e2e 写法规则的现有命中基线（见 ui/e2e-lint-baseline.txt）：只许持平，不许变多。
const E2E_LINT_RULES = ['no-synthetic-dom', 'no-sync-count-after-action'];

function loadE2eLintBaseline() {
  const baselinePath = path.join(__dirname, 'e2e-lint-baseline.txt');
  const counts = new Map();
  let text = '';
  try {
    text = readFileSync(baselinePath, 'utf8');
  } catch {
    return counts;
  }
  for (const rawLine of text.split('\n')) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const parts = line.split('|').map((part) => part.trim());
    const [file, rule, countText] = parts;
    const count = Number.parseInt(countText ?? '', 10);
    if (!file || !E2E_LINT_RULES.includes(rule) || !Number.isInteger(count)) {
      throw new Error(`ui/e2e-lint-baseline.txt：格式不对的一行：${line}`);
    }
    const key = `${file}::${rule}`;
    if (counts.has(key)) {
      throw new Error(`ui/e2e-lint-baseline.txt：「${file} + ${rule}」登记了两次`);
    }
    counts.set(key, count);
  }
  return counts;
}

const e2eLintBaseline = loadE2eLintBaseline();

function e2eBaselineAllow(ruleName, filename) {
  const rel = path.relative(__dirname, filename).split(path.sep).join('/');
  const count = e2eLintBaseline.get(`${rel}::${ruleName}`);
  return count === undefined ? 0 : count;
}

function withBaselineAllow(ruleName, rule) {
  return {
    ...rule,
    create(context) {
      const rawFilename = context.filename || context.getFilename();
      const allow = e2eBaselineAllow(ruleName, path.resolve(rawFilename));
      // 基线只在这里注入：规则本体收到的选项就是「本文件允许几处」。
      const options = allow > 0 ? [{ allow }] : context.options;
      return rule.create({ ...context, options });
    },
  };
}

const localPlugin = {
  meta: {
    name: 'orcboard-rules',
    version: '1.0.0',
  },
  rules: {
    'architecture-imports': {
      meta: {
        type: 'problem',
        docs: {
          description: 'Enforce architecture import rules and dependency hierarchy',
        },
        schema: [],
      },
      create(context) {
        const rawFilename = context.filename || context.getFilename();
        const currentFile = path.resolve(rawFilename);
        const relFile = path.relative(__dirname, currentFile).split(path.sep).join('/');

        function checkImportSource(node, importSource, isTypeOnly) {
          if (!importSource) return;

          // 1. ui/src 不许引用 ui/ 以外的路径
          if (importSource.startsWith('.')) {
            const targetPath = path.resolve(path.dirname(currentFile), importSource);
            const relTarget = path.relative(__dirname, targetPath).split(path.sep).join('/');
            if (relTarget.startsWith('..')) {
              context.report({
                node,
                message: `ui/src 不许引用 ui/ 以外的路径（${importSource}）`,
              });
              return;
            }
          }

          // 2. 画面目录 src/screens/<id>/ 不许直接引用 Radix（只许经 src/ui/）
          if (importSource.startsWith('@radix-ui/')) {
            if (!relFile.startsWith('src/ui/')) {
              context.report({
                node,
                message: '不许直接引用 Radix（只许经 src/ui/）',
              });
              return;
            }
          }

          // 解析相对引用的内部层级
          let relTarget = null;
          if (importSource.startsWith('.')) {
            const targetPath = path.resolve(path.dirname(currentFile), importSource);
            relTarget = path.relative(__dirname, targetPath).split(path.sep).join('/');
          } else if (importSource.startsWith('src/')) {
            relTarget = importSource;
          }

          // 3. 画面目录 src/screens/<id>/ 不许引用别的画面目录
          if (relFile.startsWith('src/screens/')) {
            const screenMatch = relFile.match(/^src\/screens\/([^/]+)/);
            if (screenMatch) {
              const currentScreenId = screenMatch[1];
              if (relTarget) {
                const targetScreenMatch = relTarget.match(/^src\/screens\/([^/]+)/);
                if (targetScreenMatch && targetScreenMatch[1] !== currentScreenId) {
                  context.report({
                    node,
                    message: '画面目录 src/screens/<id>/ 不许引用别的画面目录',
                  });
                  return;
                }
              }
            }
          }

          // 4. 依赖方向 app → screens / overlays → cards → parts → ui，model 只被引用
          const layers = [
            { name: 'ui', prefix: 'src/ui/', level: 1 },
            { name: 'parts', prefix: 'src/parts/', level: 2 },
            { name: 'cards', prefix: 'src/cards/', level: 3 },
            { name: 'overlays', prefix: 'src/overlays/', level: 4 },
            { name: 'screens', prefix: 'src/screens/', level: 4 },
            { name: 'app', prefix: 'src/app/', level: 5 },
          ];

          const currentLayerObj = layers.find((l) => relFile.startsWith(l.prefix));
          const isModel = relFile.startsWith('src/model/');

          if (isModel) {
            // model 只许 import type 自 api/gen/，不许引用 React，也不许引用 api 里任何运行时代码
            if (importSource === 'react' || importSource.startsWith('react/') || importSource === 'react-dom') {
              context.report({
                node,
                message: 'model 只被引用，不许引用 React',
              });
              return;
            }
            if (importSource.includes('api/')) {
              const isGen = importSource.includes('api/gen/') || (relTarget && relTarget.includes('src/api/gen/'));
              if (!isTypeOnly || !isGen) {
                context.report({
                  node,
                  message: 'model 只许 import type 自 api/gen/，不许引用 api 里任何运行时代码',
                });
                return;
              }
            }
            if (relTarget && layers.some((l) => relTarget.startsWith(l.prefix))) {
              context.report({
                node,
                message: 'model 属于底层纯数据模型，只被引用，不许引用上层目录',
              });
              return;
            }
          }

          if (currentLayerObj && relTarget) {
            const targetLayerObj = layers.find((l) => relTarget.startsWith(l.prefix));
            if (targetLayerObj) {
              // 不能引用更高层
              if (currentLayerObj.level < targetLayerObj.level) {
                context.report({
                  node,
                  message: `依赖方向违反：${currentLayerObj.name} 不许引用 ${targetLayerObj.name}（层级必须遵循 app → screens / overlays → cards → parts → ui）`,
                });
                return;
              }
              // overlays 不许引用 screens
              if (currentLayerObj.name === 'overlays' && targetLayerObj.name === 'screens') {
                context.report({
                  node,
                  message: '依赖方向违反：overlays 不许引用 screens',
                });
                return;
              }
              // ui 不许引用 app
              if (currentLayerObj.name === 'ui' && targetLayerObj.name === 'app') {
                context.report({
                  node,
                  message: '依赖方向违反：ui 不许引用 app',
                });
                return;
              }
            }
          }
        }

        return {
          ImportDeclaration(node) {
            const isTypeOnly = node.importKind === 'type';
            checkImportSource(node, node.source && node.source.value, isTypeOnly);
          },
          ExportNamedDeclaration(node) {
            if (node.source) {
              const isTypeOnly = node.exportKind === 'type';
              checkImportSource(node, node.source.value, isTypeOnly);
            }
          },
          ExportAllDeclaration(node) {
            if (node.source) {
              const isTypeOnly = node.exportKind === 'type';
              checkImportSource(node, node.source.value, isTypeOnly);
            }
          },
        };
      },
    },
    // #1170：e2e 不许自造 DOM 变化、不许用 Playwright 私有接口（现有命中见基线）
    'no-synthetic-dom': withBaselineAllow('no-synthetic-dom', noSyntheticDom),
    // #1170：操作之后不许同步数计数，要改用 expect.poll（现有命中见基线）
    'no-sync-count-after-action': withBaselineAllow('no-sync-count-after-action', noSyncCountAfterAction),
    // #1429：e2e 开页面不许直接 page.goto，统一用 gotoReady 等画面就绪（单行豁免要写原因）
    'no-direct-goto': noDirectGoto,
    'restrict-dangerously-set-inner-html': {
      meta: {
        type: 'problem',
        docs: {
          description: 'Only ui/src/parts/Markdown may use dangerouslySetInnerHTML',
        },
        schema: [],
      },
      create(context) {
        const rawFilename = context.filename || context.getFilename();
        const currentFile = path.resolve(rawFilename);
        const relFile = path.relative(__dirname, currentFile).split(path.sep).join('/');

        return {
          JSXAttribute(node) {
            if (node.name && node.name.name === 'dangerouslySetInnerHTML') {
              if (!relFile.startsWith('src/parts/Markdown/')) {
                context.report({
                  node,
                  message: '只有 ui/src/parts/Markdown 可以用 dangerouslySetInnerHTML',
                });
              }
            }
          },
        };
      },
    },
    'enforce-parts-text': {
      meta: {
        type: 'problem',
        docs: {
          description: 'Prevent rendering raw backend strings without parts/Text',
        },
        schema: [],
      },
      create(context) {
        return {
          JSXExpressionContainer(node) {
            // 仅检查作为 JSX 元素的子节点，例如 <div>{expr}</div>
            if (!node.parent || node.parent.type !== 'JSXElement') {
              return;
            }

            // 检查父组件是不是 <Text>
            const opening = node.parent.openingElement;
            if (opening && opening.name && opening.name.type === 'JSXIdentifier' && opening.name.name === 'Text') {
              return;
            }

            // 检查表达式是否直接访问后台字符串属性或使用了后台数据变量
            // 常见模式：item.text, row.summary, data.title, ask.prompt, backendString 等
            const expr = node.expression;
            let isBackendString = false;

            if (expr.type === 'MemberExpression') {
              const obj = expr.object;
              const prop = expr.property;
              // 访问后台实体属性
              const backendObjects = ['item', 'row', 'board', 'lead', 'ask', 'issue', 'worker', 'data', 'record', 'backend'];
              const backendProps = ['text', 'title', 'summary', 'prompt', 'content', 'label', 'name', 'message', 'description', 'status'];

              if (obj.type === 'Identifier' && backendObjects.includes(obj.name)) {
                isBackendString = true;
              } else if (prop.type === 'Identifier' && backendProps.includes(prop.name)) {
                isBackendString = true;
              }
            } else if (expr.type === 'Identifier') {
              if (/^(backend|rawText|serverString|backendString)/i.test(expr.name)) {
                isBackendString = true;
              }
            }

            if (isBackendString) {
              context.report({
                node,
                message: '不许直接渲染没经 parts/Text 处理的后台字符串（请使用 <Text> 组件）',
              });
            }
          },
        };
      },
    },
  },
};

export default tseslint.config(
  {
    ignores: ['node_modules/**', 'dist/**', 'src/api/gen/**', 'public/**'],
  },
  {
    files: ['**/*.ts', '**/*.tsx'],
    languageOptions: {
      parser: tseslint.parser,
      parserOptions: {
        ecmaVersion: 'latest',
        sourceType: 'module',
        ecmaFeatures: { jsx: true },
      },
    },
    plugins: {
      '@typescript-eslint': tseslint.plugin,
      local: localPlugin,
    },
    rules: {
      // 1. 禁 any
      '@typescript-eslint/no-explicit-any': 'error',

      // 2. 禁 @ts-ignore、@ts-expect-error
      '@typescript-eslint/ban-ts-comment': [
        'error',
        {
          'ts-expect-error': true,
          'ts-ignore': true,
          'ts-nocheck': true,
          'ts-check': true,
        },
      ],

      // 3. 除 as const 外禁所有类型断言（x as T、as unknown as T）
      '@typescript-eslint/consistent-type-assertions': [
        'error',
        {
          assertionStyle: 'never',
        },
      ],

      // 4 & 5. 架构依赖与路径引用规矩
      'local/architecture-imports': 'error',

      // Markdown dangerouslySetInnerHTML 限制
      'local/restrict-dangerously-set-inner-html': 'error',

      // 6. 不许直接渲染没经 parts/Text 处理的后台字符串
      'local/enforce-parts-text': 'error',

      // 单文件不超过 400 行
      'max-lines': [
        'error',
        {
          max: 400,
          skipBlankLines: true,
          skipComments: true,
        },
      ],
    },
  },
  {
    // #1170：e2e 测试的机械写法规则，只作用于 **/*.e2e.ts
    files: ['**/*.e2e.ts'],
    rules: {
      'local/no-synthetic-dom': 'error',
      'local/no-sync-count-after-action': 'error',
      'local/no-direct-goto': 'error',
    },
  },
  {
    // #1429：支架本身就是「开页面」的地方（gotoReady 自己要 goto，自测也要直接 goto 观察未就绪的样子），整目录不查
    files: ['e2e/support/**/*.e2e.ts'],
    rules: {
      'local/no-direct-goto': 'off',
    },
  },
);
