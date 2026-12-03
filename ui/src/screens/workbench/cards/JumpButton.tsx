import React, { useEffect, useState, useCallback, useRef } from 'react';

export interface JumpButtonProps {
  askingCount: number;
  targetSelector?: string;
}

/** 元素所在的那一段能看见多高：视口高，和每一层会滚的祖先的可视高，取最小 */
function visibleHeight(el: HTMLElement): number {
  let h = window.innerHeight;
  for (let p = el.parentElement; p; p = p.parentElement) {
    const oy = getComputedStyle(p).overflowY;
    if (oy === 'auto' || oy === 'scroll' || oy === 'hidden') h = Math.min(h, p.clientHeight);
  }
  return h;
}

export function JumpButton({
  askingCount,
  targetSelector = '[data-testid="ask-slot"]',
}: JumpButtonProps): React.JSX.Element | null {
  const [hidden, setHidden] = useState<boolean>(true);
  const userInteractedRef = useRef<boolean>(false);

  useEffect(() => {
    userInteractedRef.current = false;

    const check = () => {
      if (askingCount <= 0 || userInteractedRef.current) {
        setHidden(true);
        return;
      }
      const card = document.querySelector(targetSelector);
      if (!card) {
        setHidden(true);
        return;
      }
      const r = card.getBoundingClientRect();
      const inView = r.top >= 0 && r.bottom <= window.innerHeight;
      setHidden(inView);
    };

    check();

    const scroller = document.querySelector('.wbk-col-conversation');
    scroller?.addEventListener('scroll', check, { passive: true });
    window.addEventListener('scroll', check, { capture: true, passive: true });
    window.addEventListener('resize', check, { passive: true });

    const timer = setInterval(check, 300);

    return () => {
      clearInterval(timer);
      scroller?.removeEventListener('scroll', check);
      window.removeEventListener('scroll', check, true);
      window.removeEventListener('resize', check);
    };
  }, [askingCount, targetSelector]);

  const handleClick = useCallback(() => {
    userInteractedRef.current = true;
    setHidden(true);
    const card = document.querySelector(targetSelector);
    if (!card) return;

    if (card instanceof HTMLElement) {
      // 卡比能看见的那一段还高时（1440×480，#1314 D-4）居中会把卡底的「发送」「跳过（领队定）」
      // 留在时间线的裁剪框外、正好落在下面的输入区上：这时对齐卡底，按钮露出来，题目往上滚就能看
      const fits = card.getBoundingClientRect().height <= visibleHeight(card);
      card.scrollIntoView({ behavior: 'smooth', block: fits ? 'center' : 'end' });
      const first = card.querySelector<HTMLElement>(
        '.lead-answer-options button:not([disabled]), button:not([disabled]), textarea:not([disabled])',
      );
      // 落焦点不另滚：focus() 自带的滚动会打断上面的平滑滚动，把卡又拉回第一个选项那里
      if (first) {
        first.focus({ preventScroll: true });
      } else {
        card.focus({ preventScroll: true });
      }
    }
  }, [targetSelector]);

  if (askingCount <= 0) return null;

  return (
    <button
      type="button"
      className="lp-jump"
      data-lp-jump
      data-testid="jump-reminder"
      hidden={hidden}
      onClick={handleClick}
    >
      ↓ 待你回答 {askingCount}
    </button>
  );
}

export default JumpButton;
