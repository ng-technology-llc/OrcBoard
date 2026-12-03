/**
 * 不确定、未送达两种卡（种类 uncertain、undelivered）
 *
 * 数据来自发件箱条目（board.projects[*].lead.held.items[*]）。说不准送没送到时交给 Owner：
 * 显示目标窗格的屏幕尾部，给「再发一次」「领队收到了」「不发了」三个按钮；
 * 未送达的话不能由 Owner 确认收到，只给前后两个按钮。每个按钮点一次恰好一个 POST。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useMemo, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { outboxAbandon } from '../../api/endpoints/outbox-abandon';
import { outboxConfirm } from '../../api/endpoints/outbox-confirm';
import { outboxRetry } from '../../api/endpoints/outbox-retry';
import { Text } from '../../parts/Text';
import { TimeText } from '../../parts/words/TimeText';
import { readHeld } from './ask-model';
import type { HeldView } from './ask-model';
import { errorText } from './ask-util';
import './ask.css';

export interface HeldCardProps {
  /** 发件箱条目的原样对象 */
  held?: unknown;
  /** 项目名；工作台里可以不传 */
  projectName?: string;
  /** 收件人名字；有值时「领队收到了」写成「<名字> 收到了」，不传时照旧写「领队收到了」 */
  receiver?: string;
  /** 断线：按钮停用，卡底写原因 */
  offline?: boolean;
  /** 一个按钮的请求成功后调用（待你决定页用它立刻重拉看板，不等下一次轮询，卡马上收走）；失败不调 */
  onDone?: () => void;
}

type HeldAction = 'retry' | 'confirm' | 'abandon';

export function HeldCard(props: HeldCardProps): ReactElement | null {
  const view = useMemo(() => readHeld(props.held), [props.held]);
  if (!view) return null;
  return (
    <HeldCardBody
      view={view}
      projectName={props.projectName}
      receiver={props.receiver}
      offline={props.offline === true}
      onDone={props.onDone}
    />
  );
}

function HeldCardBody(props: {
  view: HeldView;
  projectName?: string;
  receiver?: string;
  offline: boolean;
  onDone?: () => void;
}): ReactElement {
  const { view, projectName, receiver, offline, onDone } = props;
  const uncertain = view.status === 'uncertain';
  const receiverName = receiver?.trim();
  const confirmLabel = receiverName ? `${receiverName} 收到了` : '领队收到了';
  const [busy, setBusy] = useState<HeldAction | null>(null);
  const [error, setError] = useState<string | null>(null);
  const busyRef = useRef(false);

  const run = useCallback(
    (action: HeldAction) => {
      if (offline || busyRef.current) return;
      busyRef.current = true;
      setBusy(action);
      setError(null);
      const params = { id: view.id };
      const call =
        action === 'retry' ? outboxRetry(params) : action === 'confirm' ? outboxConfirm(params) : outboxAbandon(params);
      call
        .then(() => onDone?.())
        .catch((err: unknown) => setError(errorText(err)))
        .finally(() => {
          busyRef.current = false;
          setBusy(null);
        });
    },
    [offline, view.id, onDone],
  );

  const disabled = offline || busy !== null;

  return (
    <article
      className={`ask-card ask-held${offline ? ' ask-card--offline' : ''}`}
      data-state="open"
      data-kind={view.status}
      data-item-id={view.id}
    >
      <header className="ask-head">
        <span className="ask-head__word">待办</span>
        {projectName ? <Text className="ask-head__project">{projectName}</Text> : null}
        {view.at ? <TimeText since={view.at} className="ask-head__time" /> : null}
      </header>
      <Text as="h3" className="ask-title">
        {uncertain ? '这句话可能没送到' : '这句话没送到'}{/* copy-ok: 契约规定的原因文字（docs/design/rules.md 发件箱表） */}
      </Text>
      {view.text ? (
        <p className="ask-note">
          <span className="ask-held__label">发出的内容</span>
          <Text className="ask-held__text">{view.text}</Text>
        </p>
      ) : null}
      {view.tail.length > 0 ? (
        <pre className="ask-tail" data-testid="screen-tail" aria-label="终端屏幕尾部">
          {view.tail.join('\n')}
        </pre>
      ) : (
        <p className="ask-note">无法读取终端屏幕</p>
      )}
      {error ? (
        <p className="ask-error" role="alert">
          <Text>{error}</Text>
        </p>
      ) : null}
      <footer className="ask-foot">
        <button type="button" className="ask-btn" disabled={disabled} onClick={() => run('retry')}>
          再发一次
        </button>
        {uncertain ? (
          <button type="button" className="ask-btn" disabled={disabled} onClick={() => run('confirm')}>
            {confirmLabel}
          </button>
        ) : null}
        <button type="button" className="ask-btn ask-btn--link" disabled={disabled} onClick={() => run('abandon')}>
          不发了
        </button>
      </footer>
      {offline ? <p className="ask-offline">无法连接看板服务，暂不能发送</p> : null}
    </article>
  );
}

export default HeldCard;
