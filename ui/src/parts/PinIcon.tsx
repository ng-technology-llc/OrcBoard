/**
 * 钉子图标（#1939）：线条 SVG，和左栏 ICONS 一套画法（24 视框、线宽 1.8、圆头圆角、颜色跟字色走）。
 * 两种：空心（没置顶，只有描边）、实心（置顶，形状填满字色）。装饰性，名字由外面的按钮给。
 * 左栏、手机领队列表都从这里拿；screens/ 不许引用 app/，所以放在 parts/。
 */

export interface PinIconProps {
  /** 实心（已置顶）；缺省空心 */
  solid?: boolean;
  size?: number;
  className?: string;
}

/** 钉帽 + 钉身一条 path：实心时填的是闭合的帽，后面那条竖线是开口线，不会被填 */
const PIN_PATH = 'M9 3.5h6l-.8 6 3.3 3.5v1.5h-11V13l3.3-3.5zM12 14.5V21';

export function PinIcon({ solid = false, size = 20, className }: PinIconProps) {
  return (
    <svg className={className} viewBox="0 0 24 24" width={size} height={size} aria-hidden="true" focusable="false"
      fill={solid ? 'currentColor' : 'none'} stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round">
      <path d={PIN_PATH} />
    </svg>
  );
}

export default PinIcon;
