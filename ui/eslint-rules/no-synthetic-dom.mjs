/**
 * local/no-synthetic-dom（#1170）
 *
 * e2e 测试不许自造 DOM 变化，也不许伸手进 Playwright 内部实现。
 *
 * 报错的两种情况：
 * 1. `page.evaluate`、`locator.evaluate`、`evaluateHandle` 的回调里出现
 *    `dispatchEvent`、`appendChild`、`insertBefore`、`insertAdjacentHTML`、
 *    `innerHTML =`、`outerHTML =`；
 * 2. 文件里 import `playwright/lib/**`，或者出现 `_addSuite`。
 *
 * 只作用于 `*.e2e.ts`（在 ui/eslint.config.js 里登记）。
 * 现有命中登记在 ui/e2e-lint-baseline.txt：一个文件的命中数不超过基线就不报错。
 */

const SYNTHETIC_METHODS = new Set([
  'dispatchEvent',
  'appendChild',
  'insertBefore',
  'insertAdjacentHTML',
]);

const HTML_PROPS = new Set(['innerHTML', 'outerHTML']);

const EVALUATE_METHODS = new Set(['evaluate', 'evaluateHandle']);

const PLAYWRIGHT_INTERNAL = '_addSuite';

function memberName(node) {
  if (!node || node.type !== 'MemberExpression') return null;
  if (!node.computed && node.property.type === 'Identifier') return node.property.name;
  if (node.computed && node.property.type === 'Literal' && typeof node.property.value === 'string') {
    return node.property.value;
  }
  return null;
}

function calleeName(callee) {
  if (!callee) return null;
  if (callee.type === 'Identifier') return callee.name;
  return memberName(callee);
}

function isFunctionNode(node) {
  return node.type === 'ArrowFunctionExpression' || node.type === 'FunctionExpression';
}

function rangeOf(node) {
  if (Array.isArray(node.range)) return node.range;
  return [node.start, node.end];
}

function insideRanges(node, ranges) {
  const [start, end] = rangeOf(node);
  return ranges.some(([outerStart, outerEnd]) => start >= outerStart && end <= outerEnd);
}

export default {
  meta: {
    type: 'problem',
    docs: {
      description:
        'e2e 测试不许在 evaluate 回调里自造 DOM 变化，也不许引用 playwright/lib 内部实现',
    },
    schema: [
      {
        type: 'object',
        properties: {
          allow: { type: 'integer', minimum: 0 },
        },
        additionalProperties: false,
      },
    ],
    messages: {
      syntheticMethod:
        '不许在 evaluate 的回调里自造事件或节点（{{name}}）：改动要由真实操作产生',
      syntheticProp:
        '不许在 evaluate 的回调里直接写 {{name}}：改动要由真实操作产生',
      playwrightLib: '不许引用 Playwright 内部实现（{{source}}）：只用公开的测试接口',
      playwrightInternal: '不许用 {{name}} 改 Playwright 内部实现：只用公开的测试接口',
      overBaseline:
        '本文件命中 {{count}} 处，基线（ui/e2e-lint-baseline.txt）允许 {{allow}} 处',
    },
  },

  create(context) {
    const options = context.options[0] || {};
    const allow = Number.isInteger(options.allow) ? options.allow : 0;

    /** evaluate 回调的区间 */
    const evaluateRanges = [];
    /** 命中：{node, kind, messageId, data} */
    const hits = [];

    function addHit(node, kind, messageId, data) {
      hits.push({ node, kind, messageId, data });
    }

    function checkImportSource(node, source) {
      if (typeof source !== 'string') return;
      if (source === 'playwright/lib' || source.startsWith('playwright/lib/')) {
        addHit(node, 'internal', 'playwrightLib', { source });
      }
    }

    return {
      CallExpression(node) {
        const name = calleeName(node.callee);
        if (EVALUATE_METHODS.has(name)) {
          for (const arg of node.arguments) {
            if (isFunctionNode(arg)) evaluateRanges.push(rangeOf(arg));
          }
        }
        if (SYNTHETIC_METHODS.has(name)) {
          addHit(node, 'synthetic', 'syntheticMethod', { name });
        }
      },

      AssignmentExpression(node) {
        const name = memberName(node.left);
        if (HTML_PROPS.has(name)) {
          addHit(node, 'synthetic', 'syntheticProp', { name });
        }
      },

      Identifier(node) {
        if (node.name === PLAYWRIGHT_INTERNAL) {
          addHit(node, 'internal', 'playwrightInternal', { name: node.name });
        }
      },

      ImportDeclaration(node) {
        checkImportSource(node, node.source.value);
      },

      ExportNamedDeclaration(node) {
        if (node.source) checkImportSource(node, node.source.value);
      },

      ExportAllDeclaration(node) {
        if (node.source) checkImportSource(node, node.source.value);
      },

      ImportExpression(node) {
        if (node.source.type === 'Literal') checkImportSource(node, node.source.value);
      },

      'Program:exit'() {
        const offenders = hits.filter(
          (hit) => hit.kind === 'internal' || insideRanges(hit.node, evaluateRanges),
        );
        if (offenders.length <= allow) return;
        for (const hit of offenders) {
          context.report({
            node: hit.node,
            messageId: hit.messageId,
            data: hit.data,
          });
        }
        if (allow > 0) {
          context.report({
            node: offenders[0].node,
            messageId: 'overBaseline',
            data: { count: offenders.length, allow },
          });
        }
      },
    };
  },
};
