/**
 * local/no-sync-count-after-action（#1170）
 *
 * 操作之后紧跟着同步数计数，等于还没等页面反应过来就断言，机器一慢就假失败
 * （评审常设不变式：真实等待上限小于 1 秒又断言了次数或先后，判 FAIL）。
 *
 * 触发条件：`await <x>.click|dblclick|press|fill|type|check|tap(...)` 或
 * `await page.keyboard.*(...)` 之后，紧跟的语句（中间没有别的 await）是
 * 一句不带 await 的 `expect(<非 Locator>).toBe|toEqual|toStrictEqual|
 * toHaveLength|toBeGreaterThan|toBeLessThan(...)`。
 *
 * 只作用于 `*.e2e.ts`（在 ui/eslint.config.js 里登记）。
 * 现有命中登记在 ui/e2e-lint-baseline.txt：不超过基线就不报错。
 */

const ACTIONS = new Set(['click', 'dblclick', 'press', 'fill', 'type', 'check', 'tap']);

const SYNC_MATCHERS = new Set([
  'toBe',
  'toEqual',
  'toStrictEqual',
  'toHaveLength',
  'toBeGreaterThan',
  'toBeLessThan',
]);

/** 这些接收者是 Playwright 的 Locator 系，断言自带重试，不算同步计数 */
const LOCATOR_RECEIVERS = new Set([
  'page',
  'locator',
  'getByRole',
  'getByText',
  'getByLabel',
  'getByPlaceholder',
  'getByTestId',
  'getByAltText',
  'getByTitle',
  'first',
  'last',
  'nth',
  'filter',
  'and',
  'or',
]);

function memberName(node) {
  if (!node || node.type !== 'MemberExpression') return null;
  if (!node.computed && node.property.type === 'Identifier') return node.property.name;
  if (node.computed && node.property.type === 'Literal' && typeof node.property.value === 'string') {
    return node.property.value;
  }
  return null;
}

function isAwait(node) {
  return Boolean(node) && node.type === 'AwaitExpression';
}

/** 取出链式调用最内层的接收者名字，例如 `page.locator('#a').first()` → 'page' */
function rootReceiver(node) {
  let current = node;
  for (;;) {
    if (!current || current.type !== 'CallExpression') return null;
    const callee = current.callee;
    if (callee.type === 'MemberExpression') {
      const name = memberName(callee);
      if (LOCATOR_RECEIVERS.has(name)) return name;
      current = callee.object;
    } else if (callee.type === 'Identifier') {
      return callee.name;
    } else {
      return null;
    }
  }
}

/** `expect(x)` 里的 x 是不是 Locator 系的东西 */
function isLocatorTarget(node) {
  if (!node) return false;
  if (node.type === 'Identifier') return false;
  if (node.type === 'CallExpression' || node.type === 'MemberExpression') {
    const receiver = rootReceiver(node);
    return receiver !== null && LOCATOR_RECEIVERS.has(receiver);
  }
  return false;
}

function isActionCall(statement) {
  if (!statement || statement.type !== 'ExpressionStatement') return false;
  const expr = statement.expression;
  if (!isAwait(expr)) return false;
  if (expr.argument.type !== 'CallExpression') return false;
  const callee = expr.argument.callee;
  const name = callee.type === 'MemberExpression' ? memberName(callee) : null;
  if (!name) return false;
  if (ACTIONS.has(name)) return true;
  // await page.keyboard.press(...) / await page.mouse.click(...)
  if (callee.type === 'MemberExpression' && callee.object.type === 'MemberExpression') {
    const owner = memberName(callee.object);
    if (owner === 'keyboard') return true;
  }
  return false;
}

function isSyncAssertion(statement) {
  if (!statement || statement.type !== 'ExpressionStatement') return false;
  const expr = statement.expression;
  if (expr.type !== 'CallExpression') return false;
  const callee = expr.callee;
  if (callee.type !== 'MemberExpression') return false;
  if (!SYNC_MATCHERS.has(memberName(callee))) return false;
  const inner = callee.object;
  if (inner.type !== 'CallExpression') return false;
  if (inner.callee.type !== 'Identifier' || inner.callee.name !== 'expect') return false;
  return !isLocatorTarget(inner.arguments[0]);
}

/** 这句话里有没有 await（包括嵌套在里面的） */
function containsAwait(node) {
  if (!node || typeof node !== 'object') return false;
  if (node.type === 'AwaitExpression') return true;
  for (const key of Object.keys(node)) {
    if (key === 'parent') continue;
    const value = node[key];
    if (Array.isArray(value)) {
      if (value.some((item) => containsAwait(item))) return true;
    } else if (value && typeof value === 'object' && typeof value.type === 'string') {
      if (containsAwait(value)) return true;
    }
  }
  return false;
}

export default {
  meta: {
    type: 'problem',
    docs: {
      description: '操作之后不许同步数计数，要改用 expect.poll 或 await expect',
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
      syncCount:
        '操作之后紧跟同步断言：改用 await expect.poll(() => …).toBe(…) 等，或先 await 页面上的断言',
      overBaseline:
        '本文件命中 {{count}} 处，基线（ui/e2e-lint-baseline.txt）允许 {{allow}} 处',
    },
  },

  create(context) {
    const options = context.options[0] || {};
    const allow = Number.isInteger(options.allow) ? options.allow : 0;

    const hits = [];

    function check(statements, startIndex) {
      for (let i = startIndex; i < statements.length; i += 1) {
        const statement = statements[i];
        if (!isSyncAssertion(statement)) continue;
        // 往前找上一条有内容的语句
        let prev = null;
        for (let j = i - 1; j >= 0; j -= 1) {
          if (statements[j].type !== 'EmptyStatement') {
            prev = statements[j];
            break;
          }
        }
        if (!prev || !isActionCall(prev)) continue;
        if (containsAwait(statement)) continue;
        hits.push(statement);
      }
    }

    return {
      BlockStatement(node) {
        check(node.body, 0);
      },
      Program(node) {
        check(node.body, 0);
      },
      'Program:exit'() {
        if (hits.length <= allow) return;
        for (const hit of hits) {
          context.report({ node: hit, messageId: 'syncCount' });
        }
        if (allow > 0) {
          context.report({
            node: hits[0],
            messageId: 'overBaseline',
            data: { count: hits.length, allow },
          });
        }
      },
    };
  },
};
