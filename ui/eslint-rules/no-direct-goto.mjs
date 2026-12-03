/**
 * local/no-direct-goto（#1429）
 *
 * e2e 用例直接 `page.goto(...)` 之后紧接着断言画面内容，画面的代码块还没换下加载占位就会假红
 * （#1352 的 openPhone 在 CI 慢时成批超时）。开页面统一用 `gotoReady`（ui/e2e/support/open-ready.ts），
 * 它等到外壳主区挂好、加载占位被换下才返回。
 *
 * 触发条件：`*.e2e.ts` 里任何 `<接收者>.goto(...)` 调用（现在只有 `page.goto`）。
 *
 * 豁免有两种，都要写明原因：
 * - 文件在 `ui/e2e/support/**`：在 ui/eslint.config.js 里关掉这条规则（支架本身要直接 goto）；
 * - 单行豁免：上一行写 `// eslint-disable-next-line local/no-direct-goto -- <原因>`，
 *   原因例如「about:blank 没有外壳」「部件目录页没有外壳」「这条用例要验加载占位」。
 */

const RULE_MESSAGE =
  '不许直接 goto，开页面改用 gotoReady（e2e/support/open-ready.ts）等画面就绪；确实不该等的，上一行写 eslint-disable-next-line 并注明原因';

export default {
  meta: {
    type: 'problem',
    docs: {
      description: 'e2e 不许直接 page.goto，开页面统一用 gotoReady 等画面就绪（#1429）',
    },
    messages: {
      directGoto: RULE_MESSAGE,
    },
    schema: [],
  },
  create(context) {
    return {
      CallExpression(node) {
        const callee = node.callee;
        if (callee.type !== 'MemberExpression' || callee.computed) return;
        if (callee.property.type !== 'Identifier' || callee.property.name !== 'goto') return;
        context.report({ node, messageId: 'directGoto' });
      },
    };
  },
};
