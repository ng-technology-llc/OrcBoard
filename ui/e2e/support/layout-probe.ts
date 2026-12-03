import type { LayoutProbeResult } from './layout-probe-types';

/**
 * 版式探针的页面内函数：在浏览器里量版式九项（横向滚动、冲出视口、叠字、最小字号、每行字数、
 * 热区尺寸与重叠、对比度、状态词记号）。layout.ts 的 measureLayout 把它交给 page.evaluate 执行。
 *
 * 这里不能引用模块作用域的东西：Playwright 只把函数源码送进页面，闭包里的变量到不了。
 * toneMarks 由调用方作为参数传进来。
 */
export interface ProbeArgs {
  strict: boolean;
  toneMarks: Record<string, string>;
}

export function probeLayout({ strict, toneMarks }: ProbeArgs): LayoutProbeResult {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const sw = document.documentElement.clientWidth;

    const vis = (el: Element): boolean => {
      const r = el.getBoundingClientRect();
      return (
        r.width > 0 &&
        r.height > 0 &&
        window.getComputedStyle(el).visibility !== 'hidden' &&
        window.getComputedStyle(el).display !== 'none'
      );
    };

    const name = (el: Element): string =>
      (el.className && typeof el.className === 'string'
        ? el.className.split(' ')[0]
        : el.tagName.toLowerCase()) +
      (el.textContent ? ':' + el.textContent.trim().slice(0, 16) : '');

    // 1. 横向滚动
    const hscroll = document.documentElement.scrollWidth > sw + 1;

    // 2. 冲出视口
    const spill: string[] = [];
    document.querySelectorAll('body *').forEach((el) => {
      if (!vis(el) || el.closest('.skip-link')) return;
      const b = el.getBoundingClientRect();
      if (b.right > sw + 1.5 || b.left < -1.5) {
        spill.push(name(el) + '@' + Math.round(b.right - sw));
      }
    });

    // 背景是不是不透明：透明、半透明都不算（半透明的条盖不住底下的字）
    const isOpaque = (color: string): boolean => {
      if (color === 'transparent') return false;
      const m = color.match(/^[a-z-]+\((.*)\)$/);
      if (!m || !m[1]) return true;
      const alpha = m[1].includes('/') ? m[1].split('/')[1] : m[1].split(',')[3];
      return alpha === undefined || parseFloat(alpha) >= 0.99;
    };

    // 被吸顶条或玻璃条盖住不是叠字：两块文字（或热区）的矩形相交，相交区中心点最上层落在
    // （fixed/sticky 且背景不透明）或（带 data-glass-bar 的玻璃条，#2311）的祖先里，
    // 而且这个祖先只包含其中一块，用户看到的是内容滚到条下面被遮住，不是两块自己叠在一起。
    // 只对带 data-glass-bar 放行 absolute：普通绝对定位的按钮底色不透明，不能自己被当成条。
    // 中心点在视口外（elementsFromPoint 取不到）时判不了，照报。
    const coveredByBar = (a: Element, b: Element, x: number, y: number): boolean => {
      const top = document.elementsFromPoint(x, y)[0];
      for (let node: Element | null = top ?? null; node; node = node.parentElement) {
        const cs = window.getComputedStyle(node);
        const pinned = cs.position === 'fixed' || cs.position === 'sticky';
        const isBar = (pinned && isOpaque(cs.backgroundColor)) || node.hasAttribute('data-glass-bar');
        if (isBar && node.contains(a) !== node.contains(b)) return true;
      }
      return false;
    };

    // 3. 叠字检查（文字重叠）
    const textOverlap: string[] = [];
    const textEls = Array.from(
      document.querySelectorAll(
        'p, span, h1, h2, h3, h4, h5, h6, li, label, .sw, [data-text]',
      ),
    ).filter(
      (el) =>
        vis(el) &&
        el.children.length === 0 &&
        Boolean(el.textContent && el.textContent.trim().length > 0),
    );

    // 用户看得见的那块：元素矩形与所有 overflow 不是 visible 的祖先矩形取交集；交集为空的（被滚动容器裁掉）不参与比较
    type Box = { left: number; top: number; right: number; bottom: number };
    const clipToScrollPort = (el: Element, box: Box): Box | null => {
      let p = el.parentElement;
      while (p) {
        const cs = window.getComputedStyle(p);
        if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') {
          const pr = p.getBoundingClientRect();
          box.left = Math.max(box.left, pr.left);
          box.top = Math.max(box.top, pr.top);
          box.right = Math.min(box.right, pr.right);
          box.bottom = Math.min(box.bottom, pr.bottom);
          if (box.right <= box.left || box.bottom <= box.top) return null;
        }
        p = p.parentElement;
      }
      return box;
    };
    const shownBox = (el: Element, r: { left: number; top: number; right: number; bottom: number }): Box | null =>
      clipToScrollPort(el, { left: r.left, top: r.top, right: r.right, bottom: r.bottom });
    // 行内元素（span 等）的 getBoundingClientRect 是整个元素的外接框：一行里两个 span 的外接框总是相交，
    // 看上去像叠字。按行量：getClientRects 每个行盒一个矩形，只比同行的矩形（同 readability.mjs 的量法）。
    const shown: Array<{ el: Element; box: Box }> = [];
    for (const el of textEls) {
      for (const r of Array.from(el.getClientRects())) {
        if (!(r.width > 0 && r.height > 0)) continue;
        const box = shownBox(el, r);
        if (box) shown.push({ el, box });
      }
    }

    const reported = new Set<string>();
    for (let i = 0; i < shown.length; i++) {
      for (let j = i + 1; j < shown.length; j++) {
        const a = shown[i];
        const b = shown[j];
        if (!a || !b) continue;
        if (a.el === b.el || a.el.contains(b.el) || b.el.contains(a.el)) continue;
        const overlapX = Math.min(a.box.right, b.box.right) - Math.max(a.box.left, b.box.left);
        const overlapY = Math.min(a.box.bottom, b.box.bottom) - Math.max(a.box.top, b.box.top);
        if (overlapX > 4 && overlapY > 4) {
          const cx = (Math.max(a.box.left, b.box.left) + Math.min(a.box.right, b.box.right)) / 2;
          const cy = (Math.max(a.box.top, b.box.top) + Math.min(a.box.bottom, b.box.bottom)) / 2;
          if (coveredByBar(a.el, b.el, cx, cy)) continue;
          const pair = `${name(a.el)}|${name(b.el)}`;
          if (reported.has(pair)) continue;
          reported.add(pair);
          textOverlap.push(pair);
        }
      }
    }

    // 4. 最小字号
    let minFs = 99;
    let minFsEl = '';
    const tw = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (tw.nextNode()) {
      const n = tw.currentNode;
      if (!n.textContent || !n.textContent.trim()) continue;
      const el = n.parentElement;
      if (!el || !vis(el) || el.closest('.skip-link')) continue;
      const fs = parseFloat(window.getComputedStyle(el).fontSize);
      if (fs < minFs) {
        minFs = fs;
        minFsEl = name(el);
      }
    }

    // 5. 每行字符数不超过 40 字
    // 按真实的行盒量（docs/design/rules.md「字号与行长」）：原来拿块的高度 / 行高当行数、拿块宽当行长，
    // 块里放了个 44px 热区的按钮（如首页「▲ 新增异常 3 处」）就会被当成多行、量出整块的宽度。
    // 行盒的高度不随子元素的 min-height 变，只随字数变。
    let maxc = 0;
    let maxEl = '';
    document
      .querySelectorAll('p, .measure, [data-measure], .shell-name, .shell-st')
      .forEach((el) => {
        if (!vis(el)) return;
        const cs = window.getComputedStyle(el);
        const fs = parseFloat(cs.fontSize) || 16;
        // 这个块里每一行的宽（按文字矩形归到同一行）：行顶相差不到半行高的算同一行
        const tops: Array<{ top: number; left: number; right: number }> = [];
        const wt = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        while (wt.nextNode()) {
          const node = wt.currentNode;
          if (!(node.textContent ?? '').trim()) continue;
          const range = document.createRange();
          range.selectNodeContents(node);
          for (const r of Array.from(range.getClientRects())) {
            if (!(r.width > 0 && r.height > 0)) continue;
            const same = tops.find((t) => Math.abs(t.top - r.top) < r.height / 2);
            if (same) {
              same.left = Math.min(same.left, r.left);
              same.right = Math.max(same.right, r.right);
            } else {
              tops.push({ top: r.top, left: r.left, right: r.right });
            }
          }
        }
        for (const line of tops) {
          const c = (line.right - line.left) / fs;
          if (c > maxc) {
            maxc = c;
            maxEl = name(el);
          }
        }
        // 一个长词把行撑出块外：行盒被裁了看不出来，按块里的字数算（与开头的规矩同一把尺）
        if (el.scrollWidth > el.clientWidth + 1) {
          const lineChars = (el.textContent ?? '').trim().length;
          if (lineChars > maxc) {
            maxc = lineChars;
            maxEl = name(el);
          }
        }
      });

    // 6 & 7. 点击热区尺寸与重叠
    const small: string[] = [];
    const rects: Array<[Element, { left: number; top: number; right: number; bottom: number }]> =
      [];
    document
      .querySelectorAll('button, a, input, select, textarea, [role="button"]')
      .forEach((el) => {
        if (!vis(el) || el.closest('.skip-link')) return;
        const target =
          el instanceof HTMLInputElement && el.type === 'checkbox' && el.closest('label')
            ? el.closest('label')!
            : el;
        const r0 = target.getBoundingClientRect();
        if (r0.width < 43.5 || r0.height < 43.5) {
          small.push(
            name(target) + ':' + Math.round(r0.width) + 'x' + Math.round(r0.height),
          );
        }
        // 重叠按用户看得见的那块算（和叠字检查同一把尺）：滚出滚动容器的控件被裁掉了，不和浮在上面的条重叠
        const seen = clipToScrollPort(target, {
          left: r0.left,
          top: r0.top,
          right: r0.right,
          bottom: r0.bottom,
        });
        if (seen) rects.push([target, seen]);
      });

    const tapOverlaps: string[] = [];
    for (let i = 0; i < rects.length; i++) {
      for (let j = i + 1; j < rects.length; j++) {
        const ra = rects[i];
        const rb = rects[j];
        if (!ra || !rb) continue;
        const [ea, a] = ra;
        const [eb, b] = rb;
        if (ea === eb || ea.contains(eb) || eb.contains(ea)) continue;
        const x = Math.min(a.right, b.right) - Math.max(a.left, b.left);
        const y = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
        if (x > 1 && y > 1) {
          // 一个在浮层上、一个在下面被盖住的页面里，是叠放，不算重叠（同叠字检查的 coveredByBar）
          const cx = (Math.max(a.left, b.left) + Math.min(a.right, b.right)) / 2;
          const cy = (Math.max(a.top, b.top) + Math.min(a.bottom, b.bottom)) / 2;
          if (coveredByBar(ea, eb, cx, cy)) continue;
          tapOverlaps.push(`${name(ea)}|${name(eb)}`);
        }
      }
    }

    // 8. 颜色对比度
    const rgb = (c: string): number[] => {
      const m = c.match(/[\d.]+/g);
      return m ? m.map(Number) : [0, 0, 0, 0];
    };
    const lum = ([r = 0, g = 0, b = 0]: number[]): number => {
      const f = (x: number): number => {
        x /= 255;
        return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4);
      };
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };
    const bgOf = (el: Element | null): number[] => {
      for (let e = el; e; e = e.parentElement) {
        const c = rgb(window.getComputedStyle(e).backgroundColor);
        if (c.length < 4 || (c[3] ?? 1) > 0.9) return c;
      }
      return [255, 255, 255];
    };

    // 量的是页面上看得见的每一段字（同 tools/drive-checks/readability.mjs 的量法），不只是状态词：
    // 只量状态词时，页面上没有状态词的画面（项目页、角色页、工作台）量到 0 个，检查等于没做。
    let minContrast = 99;
    let minContrastEl = '';
    let contrastN = 0;
    const ct = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (ct.nextNode()) {
      const node = ct.currentNode;
      const text = (node.textContent ?? '').trim();
      if (!text) continue;
      const el = node.parentElement;
      if (!el || !vis(el) || el.closest('.skip-link')) continue;
      // 被滚动容器裁掉、或根本没有盒子（display:contents 之类）的不算看得见
      const range = document.createRange();
      range.selectNodeContents(node);
      if (!Array.from(range.getClientRects()).some((r) => r.width > 1 && r.height > 1)) continue;
      contrastN++;
      const fg = rgb(window.getComputedStyle(el).color);
      const bg = bgOf(el);
      const a = lum(fg);
      const b = lum(bg);
      const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      if (ratio < minContrast) {
        minContrast = ratio;
        minContrastEl = name(el);
      }
    }

    // 9. 状态记号符合档位
    const mkBad: string[] = [];
    let swN = 0;
    if (strict) {
      // 按 StatusWord 的真实输出认：class `sw sw-<档>`、属性 data-tone、记号 `.sw-mark`。
      // 断线的状态词（sw-offline）档位恒为 end，但记号保留原来的，所以只要求记号非空。
      document.querySelectorAll('.sw').forEach((el) => {
        if (!vis(el)) return;
        swN++;
        const offline = el.classList.contains('sw-offline');
        const attr = el.getAttribute('data-tone') ?? '';
        const byClass = Object.keys(toneMarks).find((t) => el.classList.contains('sw-' + t)) ?? '';
        const tone = attr || byClass;
        const mk = el.querySelector('.sw-mark');
        const text = mk?.textContent?.trim() ?? '';
        if (!mk || !text) {
          mkBad.push(name(el) + '(无记号)');
          return;
        }
        if (offline) return;
        const expected = toneMarks[tone];
        if (expected === undefined) {
          mkBad.push(name(el) + '(档位不明:' + tone + ')');
        } else if (text !== expected) {
          mkBad.push(name(el) + '(' + tone + '应为' + expected + '实为' + text + ')');
        }
      });
    } else {
      const MK: Record<string, string> = {
        red: 'dot',
        amber: 'tri',
        blue: 'dia',
        end: 'dash',
        wait: 'ring',
        doing: 'ast',
        ok: 'check',
      };
      document.querySelectorAll('.sw, .shell-st, [data-status-tone]').forEach((el) => {
        if (!vis(el)) return;
        const tone = ['red', 'amber', 'blue', 'doing', 'end', 'wait', 'ok'].find(
          (t) => el.classList.contains(t) || el.getAttribute('data-status-tone') === t,
        );
        if (!tone) return;
        const mk = el.querySelector('.mk');
        const expected = MK[tone];
        if (!mk || (!mk.classList.contains('mk-' + expected) && !mk.textContent?.trim())) {
          mkBad.push(name(el));
        }
      });
    }

    return {
      w: vw,
      h: vh,
      hscroll,
      spill: Array.from(new Set(spill)).slice(0, 6),
      spillN: spill.length,
      textOverlap: Array.from(new Set(textOverlap)).slice(0, 6),
      textOverlapN: textOverlap.length,
      minFs: Math.round(minFs * 10) / 10,
      minFsEl,
      maxChars: Math.round(maxc * 10) / 10,
      maxCharsEl: maxEl,
      smallTaps: Array.from(new Set(small)).slice(0, 6),
      smallTapsN: small.length,
      taps: rects.length,
      tapOverlaps: Array.from(new Set(tapOverlaps)).slice(0, 6),
      tapOverlapN: tapOverlaps.length,
      minContrast: Math.round(minContrast * 100) / 100,
      minContrastEl,
      contrastN,
      swN,
      mkBad: mkBad.slice(0, 4),
      mkBadN: mkBad.length,
    };
}
