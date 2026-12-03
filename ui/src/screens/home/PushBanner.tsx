/**
 * 首页「开启通知」那一行（#2556）
 *
 * 规范：docs/design/home.md「开启通知那一行」。
 * - 本设备能开还没开（pushState() 'off'）：一行说明、按钮「开启通知」、行尾关闭键；
 *   iPhone/iPad 不是从主屏图标打开（'needs-home-screen'）：一行提示、只有关闭键；其余状态不画。
 * - 点「开启通知」：成功后这一行消失，不弹成功提示；权限被拒也消失；看板没配公钥、只读实例改成一行说明。
 * - 关闭键只隐藏到这次页面关闭，不写存储。
 * - 断线时按钮置灰；navigator.webdriver 为真时不画（现有首页 e2e 不挪位）。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import React, { useCallback, useState } from 'react';
import { enablePush, isAutomated, pushState } from '../../api/push-device';
import type { PushState } from '../../api/push-device';

export interface PushBannerProps {
  /** 和看板断线：按钮置灰 */
  offline?: boolean;
}

type Phase = 'idle' | 'busy' | 'gone' | 'no-key' | 'readonly';

const LINE_OFF = '有新的事待你决定或需要你处理时，推送到这台设备';
const LINE_HOME_SCREEN = '从主屏图标打开看板后才能开启通知';
const LINE_NO_KEY = '看板未配置推送密钥，暂时无法开启';
const LINE_READONLY = '只读实例，不能开启通知';

// 关闭只记在这次页面里：在页面里切走再回首页仍隐藏，重新打开页面照样出现
let dismissed = false;

function initialState(): PushState | null {
  if (dismissed || isAutomated()) return null;
  return pushState();
}

export function PushBanner({ offline = false }: PushBannerProps): React.JSX.Element | null {
  const [state] = useState<PushState | null>(initialState);
  const [phase, setPhase] = useState<Phase>('idle');

  const close = useCallback(() => {
    dismissed = true;
    setPhase('gone');
  }, []);

  const enable = useCallback(() => {
    if (offline || phase === 'busy') return;
    setPhase('busy');
    enablePush()
      .then((result) => {
        if (result === 'no-key') setPhase('no-key');
        else if (result === 'readonly') setPhase('readonly');
        else setPhase('gone');
      })
      .catch(() => {
        // 没开成（订阅服务出错、断网）：这一行留着，可以再点
        setPhase('idle');
      });
  }, [offline, phase]);

  if (phase === 'gone') return null;
  if (state !== 'off' && state !== 'needs-home-screen') return null;

  let line = state === 'off' ? LINE_OFF : LINE_HOME_SCREEN;
  if (phase === 'no-key') line = LINE_NO_KEY;
  if (phase === 'readonly') line = LINE_READONLY;
  const showEnable = state === 'off' && (phase === 'idle' || phase === 'busy');

  return (
    <div className="home-push" data-home-block="push">
      <p className="home-push__line">{line}</p>
      {showEnable ? (
        <button
          type="button"
          className="home-push__enable"
          disabled={offline || phase === 'busy'}
          onClick={enable}
        >
          开启通知
        </button>
      ) : null}
      <button type="button" className="home-push__close" aria-label="关闭" onClick={close}>
        <span aria-hidden="true">×</span>
      </button>
    </div>
  );
}

export default PushBanner;
