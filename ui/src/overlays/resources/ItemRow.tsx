/**
 * 一项：复选框、目录名（路径最后一段，等宽、常规字重）和大小一行，下一行一句结论（为什么、失败原因），右边的状态词和操作；
 * 完整路径、所在目录、任务、做什么、找回、已清理的找回说明都收进这一条末尾的「详情 ▸」，点开在原地展开（#2357）。
 * 单项确认在这一行下方。
 * 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text。
 */

import { useId, useState } from 'react';
import { Text } from '../../parts/Text';
import { Check, Path, Word } from './Bits';
import { OneConfirm } from './Confirms';
import { metaLines, oneLabel, recoverNote, whyNot, type CleanResult, type ResItem } from './resourcesModel';
import { useView } from './viewContext';

function IgnoredList({ files }: { files: readonly string[] }): React.JSX.Element | null {
  const [open, setOpen] = useState(false);
  if (files.length === 0) return null;
  const list = (
    <ul className="res-sublist">
      {files.map((f) => (
        <li key={f}>
          <Text>{f}</Text>
        </li>
      ))}
    </ul>
  );
  if (files.length <= 8) return list;
  return (
    <div>
      <button type="button" className="res-more" aria-expanded={open} onClick={() => setOpen(!open)}>
        {`被忽略的文件，共 ${files.length} 个 ${open ? '▾' : '▸'}`}
      </button>
      {open && list}
    </div>
  );
}

function ResultWord({ item, result }: { item: ResItem; result: CleanResult | undefined }): React.JSX.Element | null {
  const view = useView();
  if (view.currentId === item.id) return <Word tone="doing">清理中</Word>;
  if (!result) return null;
  return result.ok ? <Word tone="green">已清理</Word> : <Word tone="amber">未清理</Word>;
}

/** 路径最后一段：条目第一行只写目录名，完整路径在「详情」里 */
function lastSeg(path: string): string {
  return path.split('/').filter((s) => s !== '').pop() ?? path;
}

/** 第一行：目录名和大小 */
function NameLine({ name, size }: { name: string; size: string }): React.JSX.Element {
  return (
    <p className="res-line1">
      <Path text={lastSeg(name)} />
      {size && (
        <span className="res-size">
          <Text>{size}</Text>
        </span>
      )}
    </p>
  );
}

/** 这一条末尾的折叠入口「详情 ▸」：点开在原地展开，「▾」收起；没有可收的内容时不画 */
function Details({ show, children }: { show: boolean; children: React.ReactNode }): React.JSX.Element | null {
  const [open, setOpen] = useState(false);
  const id = useId();
  if (!show) return null;
  return (
    <>
      <button type="button" className="res-details" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
        {`详情 ${open ? '▾' : '▸'}`}
      </button>
      <div className="res-details__body" id={id} hidden={!open}>
        {children}
      </div>
    </>
  );
}

/** 完整路径：目录名之外还有上级目录时才写 */
const hasParent = (name: string): boolean => lastSeg(name) !== name;

function FullPath({ name }: { name: string }): React.JSX.Element | null {
  if (!hasParent(name)) return null;
  return (
    <p className="res-meta res-fullpath">
      <Text>{name}</Text>
    </p>
  );
}

/** 已清理的行那句找回说明：记录文件路径取自后台清理结果给的 clean.log_path */
function useRecoverNote(): string {
  const view = useView();
  return recoverNote(view.panel.data?.clean?.logPath ?? '');
}

function RecoverLine(): React.JSX.Element | null {
  const note = useRecoverNote();
  if (note === '') return null;
  return (
    <p className="res-why" data-res-recover="">
      <Text>{note}</Text>
    </p>
  );
}

export interface ItemRowProps {
  item: ResItem;
  /** 有复选框 */
  pickable: boolean;
  /** 行内的清理、关闭窗口按钮 */
  withAction: boolean;
  /** 写一行做什么（does 原句）：等待自动清理那一区没有确认可看，写在行上（#2026） */
  withDoes?: boolean;
}

/**
 * 元信息一行。「所在目录：」「任务：」「找回：」这类开头的字段名不断开（#1550）：
 * 后面的路径很长、整行按 overflow-wrap: anywhere 折，字段名单独包一层不折行，只让值折。
 */
function MetaLine({ line }: { line: string }): React.JSX.Element {
  const m = /^([^：\s]{1,6}：)(.*)$/u.exec(line);
  return (
    <p className="res-meta">
      {m ? (
        <>
          <span className="res-meta__k">{m[1]}</span>
          <Text>{m[2] ?? ''}</Text>
        </>
      ) : (
        <Text>{line}</Text>
      )}
    </p>
  );
}

export function ItemRow({ item, pickable, withAction, withDoes = false }: ItemRowProps): React.JSX.Element {
  const view = useView();
  const result = view.results.get(item.id);
  const asking = view.confirm?.kind === 'one' && view.confirm.id === item.id;
  const off = view.locked || view.blocked;
  const showAction = withAction && view.actionsOn && !(result && result.ok);
  // 大小写在第一行，元信息里不再重复
  const meta = metaLines({ ...item, size: '' });
  const note = useRecoverNote();
  const withRecover = Boolean(result && result.ok && note !== '');
  const ignored = item.cleanable === 'choose' && item.ignored.length > 0;
  const hasDetails =
    hasParent(item.name) || withRecover || meta.length > 0 || (withDoes && item.does !== '') || item.recover !== '' || ignored;
  const isChecked = view.selected.has(item.id);
  return (
    <li className={`res-item${result?.ok ? ' res-item--done' : ''}`} data-resource-id={item.id}>
      <div className="res-item__row">
        {pickable && view.actionsOn ? (
          <Check
            state={isChecked}
            label={`选中 ${item.name}`}
            disabled={off}
            onChange={() => view.setPicked([item.id], !isChecked)}
          />
        ) : (
          <span className="res-ck-gap" aria-hidden="true" />
        )}
        <div className="res-main">
          <NameLine name={item.name} size={item.size} />
          {result && !result.ok && (
            <p className="res-fail">
              <Text>{`未清理的原因：${whyNot(result.message)}`}</Text>
            </p>
          )}
          {result && result.ok && result.message && result.message !== '已清理' && (
            <p className="res-why">
              <Text>{result.message}</Text>
            </p>
          )}
          {item.reason && (
            <p className="res-why">
              <Text>{item.project && (item.object === 'worker' || item.object === 'terminal') ? `${item.project} · ${item.reason}` : item.reason}</Text>
            </p>
          )}
          <Details show={hasDetails}>
            <FullPath name={item.name} />
            {withRecover && <RecoverLine />}
            {meta.map((line) => (
              <MetaLine key={line} line={line} />
            ))}
            {withDoes && item.does && (
              <p className="res-meta">
                <Text>{item.does}</Text>
              </p>
            )}
            {item.recover && <MetaLine line={`找回：${item.recover}`} />}
            {ignored && <IgnoredList files={item.ignored} />}
          </Details>
        </div>
        <div className="res-act">
          <ResultWord item={item} result={result} />
          {item.stalled && <Word tone="amber">卡住</Word>}
          {item.stalled && item.idle && (
            <span className="res-meta">
              <Text>{`失联 ${item.idle}`}</Text>
            </span>
          )}
          {item.stalled && item.pane && (
            <button
              type="button"
              className="res-btn"
              disabled={view.panel.checkBlock !== null}
              onClick={() => view.panel.focusPane(item.pane)}
            >
              查看窗格
            </button>
          )}
          {showAction && !asking && (
            <button
              type="button"
              className="res-btn"
              disabled={off}
              ref={view.trigger(`one:${item.id}`)}
              onClick={() => view.openConfirm({ kind: 'one', id: item.id })}
            >
              {oneLabel(item)}
            </button>
          )}
        </div>
      </div>
      {asking && <OneConfirm item={item} />}
    </li>
  );
}

/** 清掉以后已不在列表上的项：只剩目录名和结果，完整路径和找回说明在「详情」里 */
export function DoneRow({ result }: { result: CleanResult }): React.JSX.Element {
  const name = result.name || result.id;
  const note = useRecoverNote();
  const withRecover = result.ok && note !== '';
  return (
    <li className="res-item res-item--done" data-resource-id={result.id}>
      <div className="res-item__row">
        <span className="res-ck-gap" aria-hidden="true" />
        <div className="res-main">
          <NameLine name={name} size="" />
          {!result.ok && (
            <p className="res-fail">
              <Text>{`未清理的原因：${whyNot(result.message)}`}</Text>
            </p>
          )}
          {result.ok && result.message && result.message !== '已清理' && (
            <p className="res-why">
              <Text>{result.message}</Text>
            </p>
          )}
          <Details show={hasParent(name) || withRecover}>
            <FullPath name={name} />
            {withRecover && <RecoverLine />}
          </Details>
        </div>
        <div className="res-act">{result.ok ? <Word tone="green">已清理</Word> : <Word tone="amber">未清理</Word>}</div>
      </div>
    </li>
  );
}
