/**
 * 「角色与模型」页（负责单：S22 / #2441，地址 `#roles`）
 * #1666：模型名经 roleView 换成全站同一个显示名
 * #1957：宽屏页名在本页自己的 PageHead 里（外壳兜底页头随之不画），窄屏页名在外壳顶栏，正文不再写页名。
 * #1664：角色表是白底分组列表 .group（styles/surfaces.css）。
 * #2441：表下显示改动记录；#2601 起远程也能改，断线时控件全部停用；接口缺新字段时保持只读显示。
 * #2676：可改的格子在 RoleEditor.tsx，改完点一次「应用」（ApplyBar.tsx）整批写，改动由 useRolesDraft.ts 管。
 * #2677：每组格子下面写此刻会用谁（nowLine.ts），只照接口的 now 写；读不到时只在页头写一行原因。
 * 不变式：没有类型断言（as const 除外）；只调 model/ 与 parts/；不写任何模型 ID 或 agent 名字面量。
 */

import { useState } from 'react';
import { rolesAction } from '../../actions/roles';
import { useBoard } from '../../api/board';
import type { HistoryEntry } from '../../api/gen/endpoints/roles';
import { clock } from '../../model/time';
import { Text } from '../../parts/Text';
import { ModelName } from '../../parts/tags';
import { PageHead } from '../../ui/PageHead';
import { ApplyBar } from './ApplyBar';
import { RoleEditor } from './RoleEditor';
import { buildRoleRows, footText, type RoleRowView } from './roleView';
import { useRolesDraft } from './useRolesDraft';
import { useRolesPoll } from './useRolesPoll';
import './roles.css';

const OFFLINE_TEXT = '无法连接看板服务，暂不能操作';
const HISTORY_INITIAL_LIMIT = 10;

function ReadOnlyRoleRow({ row }: { row: RoleRowView }) {
  return (
    <li className="group-row roles-item" data-role-key={row.key}>
      <div className="group-row__main">
        <Text className="group-row__title roles-item__title">
          {row.noModel ? `${row.roleZh}：不用模型` : row.roleZh}
        </Text>
        {!row.noModel && row.risks.length === 0 && (
          <span className="group-row__sub roles-item__model">
            <ModelName model={row.model} />
            {row.effortZh && <Text className="roles-item__effort">{` · ${row.effortZh}`}</Text>}
          </span>
        )}
        {row.risks.length > 0 && (
          <ul className="group-row__sub roles-risks">
            {row.risks.map((r) => (
              <li className="roles-risk" key={r.label}>
                <Text>{`${r.label}：`}</Text>
                <ModelName model={r.model} />
                {r.effortZh && <Text>{` · ${r.effortZh}`}</Text>}
              </li>
            ))}
          </ul>
        )}
        {!row.noModel && row.fallbackText && (
          <Text className="group-row__sub roles-item__sub">{row.fallbackText}</Text>
        )}
      </div>
      {!row.noModel && row.isLocal && <Text className="group-row__end roles-local">本机改过</Text>}
    </li>
  );
}

function HistorySection({ history, showAll, onShowAll }: { history: readonly HistoryEntry[]; showAll: boolean; onShowAll: () => void }) {
  if (history.length === 0) return null;
  const visible = showAll ? history : history.slice(0, HISTORY_INITIAL_LIMIT);
  return (
    <section className="roles-history" data-testid="roles-history">
      <h2 className="group-title roles-history__title">改动记录</h2>
      <div className="group">
        <ul className="roles-history__list">
          {visible.map((entry, idx) => {
            const timeText = entry.at ? clock(entry.at) : '';
            return (
              <li className="group-row roles-history__item" key={`${entry.at ?? idx}-${idx}`}>
                {timeText && <Text className="roles-history__at">{timeText}</Text>}
                <code className="roles-history__cmd">{entry.command}</code>
              </li>
            );
          })}
        </ul>
        {!showAll && history.length > HISTORY_INITIAL_LIMIT && (
          <button type="button" className="roles-history__more" onClick={onShowAll}>
            <Text>{`显示全部 ${history.length} 条`}</Text>
          </button>
        )}
      </div>
    </section>
  );
}

export function RolesPage() {
  const board = useBoard();
  const { query, now, checking } = useRolesPoll();
  const data = query.data;

  const [showAllHistory, setShowAllHistory] = useState(false);

  const rows = buildRoleRows(data?.roles ?? {});
  const boardReady = board.data !== undefined;
  const remote = Boolean(board.data?.access?.remote);
  const offline = board.isDisconnected;
  // #2601：远程也能改（应用只发 apply，看板按请求体只放行本机已定义的选项）；断线或还没读到看板时停用
  const locked = !boardReady || offline || !rolesAction.canRun?.({ remote });
  const draft = useRolesDraft(data, rows, locked);

  const hasTable = Boolean(data?.roles && Object.keys(data.roles).length > 0);
  // 读取失败的原因：响应体里的 error（领队技能那边读不到），或网络层的错误
  const reason = data?.error ?? (query.error ? query.error.message || '网络没有连上' : null);

  if (!hasTable && reason) {
    return (
      <section className="roles-page" data-testid="roles-page">
        <PageHead title="角色与模型" />
        <p className="roles-error-only">
          <Text>{`▲ 读不到领队技能里的模型表：${reason}`}</Text>{/* copy-ok: 验收判据原文 */}
        </p>
      </section>
    );
  }
  if (!data || !data.roles) {
    return (
      <section className="roles-page" data-testid="roles-page">
        <PageHead title="角色与模型" />
        <p className="roles-meta">正在读取…</p>
      </section>
    );
  }

  const readClock = clock(data.fetched_at);
  const modified = data.last_modified ? clock(data.last_modified) : '';
  const agents = data.agents;
  const modelOptions = data.model_options;
  const canEdit = Boolean(agents && modelOptions && Object.keys(agents).length > 0);
  const history = data.history ?? [];

  return (
    <section className="roles-page" data-testid="roles-page">
      <PageHead title="角色与模型" />
      <div className="roles-head">
        <p className="roles-desc">
          <Text>领队派工时按这张表选模型。改完点「应用」才写进本机的表，下一项起生效：之后新开工的工人按新表，工作中的工人不换。</Text>
        </p>
        {reason && (
          <p className="roles-banner" role="status">
            <Text>{`▲ 刚才没读到最新的表（${reason}），下面是 ${readClock} 读到的`}</Text>{/* copy-ok: 验收判据原文 */}
          </p>
        )}
        {draft.conflictText && (
          <p className="roles-banner" role="status">
            <Text>{draft.conflictText}</Text>
          </p>
        )}
        {canEdit && offline && (
          <p className="roles-notice" data-offline="true">
            <Text>{OFFLINE_TEXT}</Text>
          </p>
        )}
        <p className="roles-meta">
          <Text>{modified ? `${readClock} 读取 · 最近一次修改 ${modified}` : `${readClock} 读取`}</Text>
        </p>
        {data.now_error && (
          <p className="roles-meta">
            <Text>{`无法读取此刻会用谁：${data.now_error}`}</Text>{/* copy-ok: #2677 单子原文 */}
          </p>
        )}
      </div>

      {/* 分组列表（#1664，样稿 A）：行与行之间不画线 */}
      <ul className="group roles-list">
        {rows.map((row) => {
          if (!canEdit || !agents || !modelOptions || row.noModel) {
            return <ReadOnlyRoleRow key={row.key} row={row} />;
          }
          return (
            <RoleEditor
              key={row.key}
              row={row}
              agents={agents}
              modelOptions={modelOptions}
              draft={draft}
              disabled={locked || draft.applying}
              now={now?.roles[row.key]}
              checking={checking}
            />
          );
        })}
      </ul>

      <HistorySection history={history} showAll={showAllHistory} onShowAll={() => setShowAllHistory(true)} />

      <p className="roles-foot">
        <Text>{footText(data)}</Text>
      </p>

      <ApplyBar
        count={draft.count}
        applying={draft.applying}
        locked={locked}
        error={draft.applyError}
        onDiscard={draft.discard}
        onApply={draft.apply}
      />
    </section>
  );
}

export default RolesPage;
