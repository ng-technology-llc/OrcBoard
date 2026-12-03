/**
 * 模型设置对话框（overlays/models，负责单：S23）
 *
 * 入口：#models（左栏底部「模型设置」、更多抽屉）。关闭即回到打开它的原画面。
 * 数据：GET /api/models 与 POST /api/models（选模型只发 job 与 model；「自定义地址」一块另发 direct，见 DirectAddress）；
 * 远程访问时（#2601）各项下拉照样能选，只有自定义地址四栏只读；断线时全部停用。
 * 外框经 ui/Sheet（#1662）：≥1024 居中浮卡，窄于 1024 底部升起的全高面板；头部（标题 20 加粗、右边圆形关闭）
 * 由 Sheet 画，和存储清理同一个样子。不直接引用 Radix。
 * 不变式：没有类型断言（as const 除外）。画面不引用别的画面。
 */

import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Sheet } from '../../ui/Sheet';
import { useBoard } from '../../api/board';
import { updateModels, useModels } from '../../api/endpoints/models';
import type { ApiModels } from '../../api/gen/endpoints/models';
import { clock } from '../../model/time';
import { DirectAddress, type DirectNote } from './DirectAddress';
import { saveDirect } from './directApi';
import { ModelJobRow, type SavedNote } from './ModelJobRow';
import { rememberedOpener } from './opener';
import './models.css';
import {
  JOB_ORDER,
  directSaveBody,
  modelName,
  withModel,
  type JobKey,
} from './modelsText';

/** 与 app/OverlayHost.tsx 的 OVERLAY_CLOSE_EVENT 同名（弹层不引用 app/） */
const CLOSE_EVENT = 'ab-overlay-close';
const MODELS_OVERLAY_ID = 'models';

/** #2601：远程只读的只剩自定义地址一块（四栏会写进本机要跑的命令） */
const LOCAL_ONLY_TEXT = '自定义地址的四栏只能在本机修改';
/** 与 features 其他画面断线时的停用说明同一句（F.6 断线） */
const OFFLINE_TEXT = '无法连接看板服务，暂不能操作';

const noticeStyle: CSSProperties = {
  margin: '12px 0',
  fontSize: '15px',
  color: '#555555',
  overflowWrap: 'anywhere',
  // 正文块每行不超过 40 字（docs/design/rules.md「字号与行长」）
  maxWidth: '40em',
};

/** 七项放一个白块：白底 24 圆角（分组列表，项和项之间不画线，#2356） */
const groupStyle: CSSProperties = {
  margin: '12px 0',
  padding: '0 16px',
  background: '#FFFFFF',
  borderRadius: '24px',
  minWidth: 0,
};

const linkStyle: CSSProperties = {
  color: '#000000',
  textDecoration: 'underline',
  // 可点区域门槛（docs/design/rules.md「可点区域」）：链接也至少 44 高
  display: 'inline-flex',
  alignItems: 'center',
  minHeight: '44px',
};

const footStyle: CSSProperties = {
  marginTop: '12px',
  fontSize: '15px',
  color: '#555555',
  overflowWrap: 'anywhere',
};

interface SaveInput {
  job: JobKey;
  model: string;
}

export function ModelsDialog() {
  const queryClient = useQueryClient();
  const models = useModels();
  const board = useBoard();
  const remote = Boolean(board.data?.access?.remote);
  const offline = board.isDisconnected;
  // #2601：七项下拉只在断线时停用；自定义地址四栏远程或断线时都只读
  const jobsLocked = offline;
  const directLocked = remote || offline;

  // 打开时的触发控件。焦点陷阱撤掉以后（卸载时）才放回它，否则会被弹层拉回去。
  // 先用点过的入口（Safari 点按钮不给它焦点），没有点过（直接用地址打开）才退回当前焦点
  const [opener] = useState<HTMLElement | null>(
    () => rememberedOpener() ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null),
  );
  const dismissedRef = useRef(false);
  const [saved, setSaved] = useState<Partial<Record<JobKey, SavedNote>>>({});
  const [saveFailed, setSaveFailed] = useState(false);
  const [directNote, setDirectNote] = useState<DirectNote | undefined>(undefined);
  const [directError, setDirectError] = useState('');

  // 自定义地址：保存或清空都经这一条；回包就是新的 GET 形状，直接放进缓存，再让它重新拉一遍
  const saveAddress = useMutation({
    mutationFn: (draft: { url: string; model: string; timeout: string }) => {
      const parsed = directSaveBody(draft);
      if ('error' in parsed) return Promise.reject(new Error(parsed.error));
      return saveDirect(parsed.body);
    },
    onMutate: () => {
      setDirectError('');
      setDirectNote(undefined);
    },
    onError: (error) => {
      setDirectError(error instanceof Error ? error.message : '请求失败');
    },
    onSuccess: (reply, draft) => {
      queryClient.setQueryData<ApiModels>(['models'] as const, reply);
      setDirectNote({
        text: draft.url.trim() === '' ? '已停用直连' : '已保存',
        reverted: reply.direct_reverted ?? [],
      });
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['models'] as const });
    },
  });

  const save = useMutation({
    mutationFn: (input: SaveInput) => updateModels({ job: input.job, model: input.model }),
    onMutate: async (input: SaveInput) => {
      setSaveFailed(false);
      await queryClient.cancelQueries({ queryKey: ['models'] as const });
      const previous = queryClient.getQueryData<ApiModels>(['models'] as const);
      if (previous) {
        queryClient.setQueryData<ApiModels>(['models'] as const, withModel(previous, input.job, input.model));
      }
      return { previous };
    },
    onError: (_error, _input, context) => {
      if (context?.previous) {
        queryClient.setQueryData<ApiModels>(['models'] as const, context.previous);
      }
      setSaveFailed(true);
    },
    onSuccess: (_data, input) => {
      setSaved((prev) => ({ ...prev, [input.job]: { model: input.model, clock: clock(Date.now()) } }));
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['models'] as const });
    },
  });

  useEffect(
    () => () => {
      if (!dismissedRef.current || !opener) return;
      // 卸载时焦点陷阱已撤；推迟一拍，等 Radix 自己的归还结束
      setTimeout(() => {
        if (opener.isConnected) opener.focus();
      }, 0);
    },
    [opener],
  );

  function handleOpenChange(open: boolean) {
    if (open) return;
    dismissedRef.current = true;
    // 请求关闭：由 app/OverlayHost 回到原画面（弹层不引用 app/）
    window.dispatchEvent(new CustomEvent(CLOSE_EVENT, { detail: MODELS_OVERLAY_ID }));
  }

  function handleChoose(job: JobKey, model: string) {
    save.mutate({ job, model });
  }

  const data = models.data;
  const defaultName = data ? modelName(data.available, data.default) : '';

  return (
    <Sheet open onOpenChange={handleOpenChange} title="模型设置" className="models-sheet">
      <p style={noticeStyle}>
        这里是看板自己用的模型。领队派工时各角色用哪个模型，在
        <a href="#roles" style={linkStyle}>
          「工人模型」
        </a>
        里看。
      </p>

      {offline ? (
        <p style={noticeStyle} data-offline="true">
          {OFFLINE_TEXT}
        </p>
      ) : null}

      {models.isError ? (
        <div role="alert" style={noticeStyle}>
          <p style={{ margin: 0 }}>无法读取模型设置</p>
          <button type="button" onClick={() => void models.refetch()} style={{ marginTop: '8px' }}>
            重试
          </button>
        </div>
      ) : null}

      {!data && !models.isError ? <p style={noticeStyle}>正在读取</p> : null}

      {data ? (
        <div style={groupStyle} data-models-group="jobs">
          {JOB_ORDER.map((key) => {
            const job = data.jobs[key];
            return (
              <ModelJobRow
                key={key}
                jobKey={key}
                job={job}
                defaultId={data.default}
                disabled={jobsLocked}
                saved={saved[key]}
                value={job.model}
                directConfigured={data.direct?.configured ?? false}
                onChoose={(model) => handleChoose(key, model)}
              />
            );
          })}
        </div>
      ) : null}

      {data?.direct ? (
        <DirectAddress
          direct={data.direct}
          disabled={directLocked}
          busy={saveAddress.isPending}
          note={directNote}
          error={directError}
          onSave={(draft) => saveAddress.mutate(draft)}
        />
      ) : null}

      {/* 远程只读的只有自定义地址：块下面写一次原因（#2356、#2601） */}
      {remote && data?.direct ? (
        <p style={noticeStyle} data-local-only="true">
          {LOCAL_ONLY_TEXT}
        </p>
      ) : null}

      {saveFailed ? (
        <p role="alert" style={footStyle}>
          保存失败，设置未改动。
        </p>
      ) : null}

      {data ? (
        <footer style={footStyle}>
          默认模型：{defaultName}。与执行任务的 agent 共用额度的模型，见各项下方说明。
        </footer>
      ) : null}
    </Sheet>
  );
}
