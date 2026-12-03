/**
 * 模型设置里的「自定义地址」一块：地址、模型名、超时、认证命令四栏，保存写 ~/.config/orcboard/direct.json
 *
 * 数据：GET /api/models 回包的 direct（地址、模型名、超时、密钥有没有、认证命令和它最近一次取用的结果，列不出代理上的模型时的原因 list_error，#2602）。
 * 密钥不进界面：这里只显示一行「有没有」或「由命令提供」，没配时给出终端命令，输入框里没有密钥栏，请求体里也没有。
 * 认证命令（#2090）是一个可执行文件的路径，后台运行它取密钥；界面只看到路径和取用成没成功。地址留空再保存就停用直连。
 * 远程访问或断线时四栏只读、保存键停用。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useState, type CSSProperties } from 'react';
import type { ApiModels } from '../../api/gen/endpoints/models';
import { Text } from '../../parts/Text';
import {
  KEY_COMMAND,
  KEY_PENDING_TEXT,
  directSaveBody,
  keyCommandText,
  keyStatusText,
  revertedText,
  type DirectDraft,
} from './modelsText';

type DirectView = NonNullable<ApiModels['direct']>;

export interface DirectNote {
  /** 保存成功后的一句：已保存，或已停用直连 */
  text: string;
  /** 清空地址时退回默认模型的用途名 */
  reverted: readonly { job: string; label: string }[];
}

export interface DirectAddressProps {
  direct: DirectView;
  disabled: boolean;
  busy: boolean;
  /** 上一次保存的结果；失败时为 error */
  note?: DirectNote;
  error?: string;
  onSave: (draft: Required<DirectDraft>) => void;
}

const sectionStyle: CSSProperties = {
  padding: '12px 0',
  borderBottom: '1px solid #d8d8d8',
  minWidth: 0,
};

const textStyle: CSSProperties = {
  margin: '4px 0 0',
  fontSize: '15px',
  color: '#555555',
  overflowWrap: 'anywhere',
  maxWidth: '40em',
};

const fieldStyle: CSSProperties = {
  display: 'block',
  marginTop: '8px',
  fontSize: '15px',
};

const inputStyle: CSSProperties = {
  display: 'block',
  width: '100%',
  minWidth: 0,
  maxWidth: '100%',
  // 可点区域门槛（docs/design/rules.md「可点区域」）：输入框至少 44 高
  minHeight: '44px',
  marginTop: '4px',
  padding: '6px 8px',
  fontSize: '15px',
  boxSizing: 'border-box',
};

const buttonStyle: CSSProperties = {
  minWidth: '44px',
  minHeight: '44px',
  marginTop: '12px',
  padding: '0 16px',
  background: '#ffffff',
  color: '#000000',
  border: '1px solid #000000',
  fontSize: '15px',
  cursor: 'pointer',
};

const errorStyle: CSSProperties = { ...textStyle, color: '#9a5b00' };

const codeStyle: CSSProperties = {
  display: 'block',
  marginTop: '4px',
  padding: '6px 8px',
  background: '#f3f3f3',
  fontSize: 'var(--fs-meta)',
  overflowWrap: 'anywhere',
  userSelect: 'all',
};

export function DirectAddress({ direct, disabled, busy, note, error, onSave }: DirectAddressProps) {
  const [url, setUrl] = useState(direct.url);
  const [model, setModel] = useState(direct.model);
  const [timeout, setTimeoutText] = useState(direct.timeout === null ? '' : String(direct.timeout));
  const savedCommand = direct.key_command ?? '';
  const [keyCommand, setKeyCommand] = useState(savedCommand);

  // 后台回包（保存后重新读取）换了值，输入框跟着换；没换就不动，免得打断正在输入的人
  useEffect(() => {
    setUrl(direct.url);
    setModel(direct.model);
    setTimeoutText(direct.timeout === null ? '' : String(direct.timeout));
    setKeyCommand(savedCommand);
  }, [direct.url, direct.model, direct.timeout, savedCommand]);

  const parsed = directSaveBody({ url, model, timeout, keyCommand });
  // 环境变量和钥匙串优先；都没有时才用认证命令
  const keyState = direct.key_set ? 'set' : savedCommand !== '' ? 'command' : 'unset';
  const localError = 'error' in parsed ? parsed.error : '';

  return (
    <section data-direct-block="true" aria-labelledby="models-direct-title" style={sectionStyle}>
      <h2 id="models-direct-title" style={{ margin: 0, fontSize: '17px', fontWeight: 600 }}>
        自定义地址
      </h2>
      <p style={textStyle}>
        七项用途都能直连自己的模型服务，不必每次启动命令行。保存后，各项下拉里列出代理上的全部模型（「直连 · 模型名」），每次打开模型设置时重新读取。地址留空再保存，就停用直连。
      </p>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (!disabled && !busy) onSave({ url, model, timeout, keyCommand });
        }}
      >
        <label htmlFor="models-direct-url" style={fieldStyle}>
          地址（完整的 /chat/completions）
          <input
            id="models-direct-url"
            type="url"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            placeholder="https://example.com/v1/chat/completions"
            value={url}
            readOnly={disabled}
            style={inputStyle}
            onChange={(event) => setUrl(event.target.value)}
          />
        </label>
        <label htmlFor="models-direct-model" style={fieldStyle}>
          模型名（列不出模型时用这一个）
          <input
            id="models-direct-model"
            type="text"
            autoComplete="off"
            spellCheck={false}
            value={model}
            readOnly={disabled}
            style={inputStyle}
            onChange={(event) => setModel(event.target.value)}
          />
        </label>
        <label htmlFor="models-direct-timeout" style={fieldStyle}>
          超时（秒，可空）
          <input
            id="models-direct-timeout"
            type="text"
            inputMode="decimal"
            autoComplete="off"
            value={timeout}
            readOnly={disabled}
            style={inputStyle}
            onChange={(event) => setTimeoutText(event.target.value)}
          />
        </label>
        <label htmlFor="models-direct-key-command" style={fieldStyle}>
          认证命令（可执行文件路径，可空；运行它取得访问凭据）
          <input
            id="models-direct-key-command"
            type="text"
            autoComplete="off"
            spellCheck={false}
            placeholder="/usr/local/bin/print-token"
            value={keyCommand}
            readOnly={disabled}
            style={inputStyle}
            onChange={(event) => setKeyCommand(event.target.value)}
          />
        </label>
        {localError ? (
          <p role="alert" style={errorStyle} data-direct-error="local">
            {localError}
          </p>
        ) : null}
        <button type="submit" disabled={disabled || busy || localError !== ''} style={buttonStyle}>
          保存地址
        </button>
      </form>
      {error ? (
        <p role="alert" style={errorStyle} data-direct-error="save">
          <Text>{`保存失败：${error}`}</Text>
        </p>
      ) : null}
      {note ? (
        <p role="status" style={textStyle} data-direct-saved="true">
          <Text>{revertedText(note.reverted) ? `${note.text}。${revertedText(note.reverted)}` : note.text}</Text>
        </p>
      ) : null}
      {direct.configured && direct.list_error ? (
        <p style={textStyle} data-direct-list-error="true">
          <Text>{direct.list_error}</Text>
        </p>
      ) : null}
      {direct.configured ? (
        <div data-direct-key={keyState}>
          <p style={textStyle}>
            {keyState === 'command'
              ? keyCommandText(savedCommand, direct.key_command_ok ?? null)
              : keyStatusText(direct.key_set)}
          </p>
          {keyState === 'unset' ? <code style={codeStyle}>{KEY_COMMAND}</code> : null}
        </div>
      ) : (
        <div data-direct-key="pending">
          <p style={textStyle}>{KEY_PENDING_TEXT}</p>
          <code style={codeStyle}>{KEY_COMMAND}</code>
        </div>
      )}
    </section>
  );
}
