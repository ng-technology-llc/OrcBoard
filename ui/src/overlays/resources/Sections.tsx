/**
 * 存储清理对话框的各个区：等待自动清理（#2026，原来的可直接清理）、无法自动判断（四组）、卡住的工人、不可清理（折起）、未检查。
 * 区标题 22（窄屏 20）加粗，分组名 17 加粗，路径等宽常规字重。
 * 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text。
 */

import { useState } from 'react';
import { Text } from '../../parts/Text';
import { Check, type CheckState } from './Bits';
import { DoneRow, ItemRow } from './ItemRow';
import { autoNote, autoTitle, CAUSES, chooseByCause, type CleanResult, type ResItem, type Unchecked } from './resourcesModel';
import { useView } from './viewContext';

function Heading({ title, count }: { title: string; count: number }): React.JSX.Element {
  return (
    <h2 className="res-h">
      <span>{title}</span> <span>{`${count} 项`}</span>
    </h2>
  );
}

/**
 * 没有可清理的项（可直接清理、无法自动判断都空，也没有清理中或刚清完的结果）时写一句「没有可清理的项目」（#1550、#1662）。
 * 「卡住的工人」「不可清理」照旧在下面列出，它们本来就不能清。
 */
export function NothingToClean(): React.JSX.Element | null {
  const view = useView();
  const { auto, choose } = view.parts;
  const cleaning = (view.panel.data?.clean?.ids.length ?? 0) > 0 && view.locked;
  if (auto.length > 0 || choose.length > 0 || view.results.size > 0 || cleaning) return null;
  return <p className="res-empty">没有可清理的项目</p>;
}

/**
 * 原来的「可直接清理」区（#2026）：这些项由看板自己清，折成一行「等待自动清理 N 项 ▸」，点开后每行写做什么和怎么找回，
 * 没有按钮、没有复选框。自动清理暂停时标题改成「自动清理已暂停 · N 项没有清」，下面写原因、「领队会处理」和 Owner 能做的事，
 * 每行恢复单项确认；没有一次清一整区的按钮。
 */
export function AutoSection(): React.JSX.Element | null {
  const view = useView();
  const [open, setOpen] = useState(false);
  const { auto } = view.parts;
  const present = new Set([...auto, ...view.parts.choose, ...view.parts.keep].map((i) => i.id));
  const gone: CleanResult[] = [...view.results.values()].filter(
    (r) => !present.has(r.id) && view.panel.known[r.id]?.cleanable !== 'choose',
  );
  const cleaningIds = view.panel.data?.clean?.ids.length ?? 0;
  const cleaning = view.locked && cleaningIds > 0;
  const count = auto.length > 0 ? auto.length : cleaning ? cleaningIds : 0;
  if (count === 0 && gone.length === 0) return null;
  const paused = view.panel.data?.autoClean?.pausedReason ?? null;
  const title = autoTitle(count, paused);
  const note = autoNote(auto);
  return (
    <section className="res-sec" aria-label={title}>
      <h2 className="res-h">
        <button type="button" className="res-sec-t" aria-expanded={open} aria-controls="res-auto-list" onClick={() => setOpen(!open)}>
          <span>{title}</span>{' '}
          <span className="res-grp-ar" aria-hidden="true">
            {open ? '▾' : '▸'}
          </span>
        </button>
      </h2>
      {paused && (
        <>
          <p className="res-note">
            <Text>{paused}</Text>
            {' · 领队会处理'}
          </p>
          <p className="res-note">不用做什么，这些项不会被清；要马上清某一项，可以在这一行点『确认清理』</p>
        </>
      )}
      <div id="res-auto-list" hidden={!open}>
        {note && (
          <p className="res-note">
            <Text>{note}</Text>
          </p>
        )}
        <ul className="res-list">
          {auto.map((item) => (
            <ItemRow key={item.id} item={item} pickable={false} withAction={paused !== null} withDoes />
          ))}
          {gone.map((r) => (
            <DoneRow key={r.id} result={r} />
          ))}
        </ul>
      </div>
    </section>
  );
}

function groupState(ids: readonly string[], selected: ReadonlySet<string>): CheckState {
  const n = ids.filter((id) => selected.has(id)).length;
  if (n === 0 || ids.length === 0) return false;
  return n === ids.length ? true : 'mixed';
}

function CauseGroup({ causeKey, name, loss, list }: { causeKey: string; name: string; loss: string; list: ResItem[] }): React.JSX.Element {
  const view = useView();
  const open = view.isOpenGroup(causeKey);
  const ids = list.map((i) => i.id);
  const state = groupState(ids, view.selected);
  const pickedN = ids.filter((id) => view.selected.has(id)).length;
  const gone = [...view.results.values()].filter(
    (r) => !list.some((i) => i.id === r.id) && view.panel.known[r.id]?.cleanable === 'choose' && view.panel.known[r.id]?.cause === causeKey,
  );
  return (
    <div className={`res-grp${open ? ' is-open' : ''}`} data-res-group={causeKey}>
      <div className="res-grp-h">
        {view.actionsOn ? (
          <Check
            state={state}
            label={`选中这一组：${name} ${list.length} 项`}
            disabled={view.locked || view.blocked || list.length === 0}
            onChange={() => view.setPicked(ids, state !== true)}
          />
        ) : (
          <span className="res-ck-gap" aria-hidden="true" />
        )}
        <button
          type="button"
          className="res-grp-t"
          aria-expanded={open}
          aria-controls={`res-grp-${causeKey}`}
          onClick={(e) => {
            e.currentTarget.focus();
            view.toggleGroup(causeKey);
          }}
        >
          <span className="res-grp-name">{name}</span>{' '}
          <span className="res-grp-n">{`${list.length} 项${pickedN ? ` · 勾了 ${pickedN} 项` : ''}`}</span>{' '}
          <span className="res-grp-loss">{loss}</span>{' '}
          <span className="res-grp-ar" aria-hidden="true">
            {open ? '▾' : '▸'}
          </span>
        </button>
      </div>
      <ul className="res-list" id={`res-grp-${causeKey}`} hidden={!open}>
        {list.map((item) => (
          <ItemRow key={item.id} item={item} pickable withAction />
        ))}
        {gone.map((r) => (
          <DoneRow key={r.id} result={r} />
        ))}
      </ul>
    </div>
  );
}

export function ChooseSection(): React.JSX.Element | null {
  const view = useView();
  const { choose } = view.parts;
  if (choose.length === 0) return null;
  return (
    <section className="res-sec" aria-label="无法自动判断">
      <Heading title="无法自动判断" count={choose.length} />
      <p className="res-note">按原因分组。勾选后在底部清理，也可以逐项处理</p>
      {CAUSES.map((c) => {
        const list = chooseByCause(choose, c.key);
        return list.length === 0 ? null : <CauseGroup key={c.key} causeKey={c.key} name={c.name} loss={c.loss} list={list} />;
      })}
    </section>
  );
}

export function StalledSection(): React.JSX.Element | null {
  const view = useView();
  const { stalled } = view.parts;
  if (stalled.length === 0) return null;
  return (
    <section className="res-sec" aria-label="卡住的工人">
      <h3 className="res-grp-name">{`卡住的工人 ${stalled.length} 项`}</h3>
      <ul className="res-list">
        {stalled.map((item) => (
          <ItemRow key={item.id} item={item} pickable={false} withAction={false} />
        ))}
      </ul>
    </section>
  );
}

export function KeepSection(): React.JSX.Element | null {
  const view = useView();
  const [open, setOpen] = useState(false);
  const { keep } = view.parts;
  if (keep.length === 0) return null;
  return (
    <section className="res-sec" aria-label="不可清理">
      <button type="button" className="res-grp-t res-keep-t" aria-expanded={open} aria-controls="res-keep" onClick={() => setOpen(!open)}>
        <span className="res-grp-name">不可清理</span> <span className="res-grp-n">{`${keep.length} 项`}</span>{' '}
        <span className="res-grp-ar" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>
      <ul className="res-list" id="res-keep" hidden={!open}>
        {keep.map((item) => (
          <ItemRow key={item.id} item={item} pickable={false} withAction={false} />
        ))}
      </ul>
    </section>
  );
}

export function UncheckedBlock({ list }: { list: readonly Unchecked[] }): React.JSX.Element | null {
  if (list.length === 0) return null;
  return (
    <section className="res-unchecked" aria-label="未检查的类别">
      <p className="res-note">{`有 ${list.length} 类未检查`}</p>
      <ul className="res-sublist">
        {list.map((u, i) => (
          <li key={`${i}-${u.line}`}>
            <Text>{u.reason}</Text>
          </li>
        ))}
      </ul>
    </section>
  );
}
