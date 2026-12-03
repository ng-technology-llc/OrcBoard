import { readFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import type { Board } from '../../src/api/types';
import { applyPatch } from './scenario';
import { SCENES_DIR } from './contract-ajv';

export interface ScenarioAfterRule {
  on: string;
  patch: Record<string, unknown>;
}

export interface ScenarioFile {
  base: string;
  patch?: Record<string, unknown>;
  after?: ScenarioAfterRule[];
}

function isScenarioFile(val: unknown): val is ScenarioFile {
  if (typeof val !== 'object' || val === null || !('base' in val)) return false;
  return typeof val.base === 'string';
}

/**
 * 从文件系统或字面量解析完整场景数据
 */
export function readScenario(scene: string | ScenarioFile | Board | Record<string, unknown>): {
  board: Board;
  after: ScenarioAfterRule[];
} {
  if (typeof scene === 'object' && scene !== null && !('base' in scene)) {
    const board: Board = 'board' in scene
      ? JSON.parse(JSON.stringify(scene))
      : { board: JSON.parse(JSON.stringify(scene)) };
    return { board, after: [] };
  }

  let scenarioObj: ScenarioFile;
  if (typeof scene === 'string') {
    const candNames = [
      scene,
      scene + '.json',
      scene.startsWith('base-') ? scene : 'base-' + scene,
      scene.startsWith('base-') ? scene + '.json' : 'base-' + scene + '.json',
    ];
    let filePath: string | null = null;
    for (const name of candNames) {
      const p = join(SCENES_DIR, name);
      if (existsSync(p)) {
        filePath = p;
        break;
      }
    }
    if (!filePath) throw new Error(`场景文件未找到：${scene}`);
    const raw: Record<string, unknown> = JSON.parse(readFileSync(filePath, 'utf8'));
    if (raw.board && !raw.base) {
      const directBoard: Board = JSON.parse(readFileSync(filePath, 'utf8'));
      return { board: directBoard, after: [] };
    }
    scenarioObj = JSON.parse(readFileSync(filePath, 'utf8'));
  } else if (isScenarioFile(scene)) {
    scenarioObj = scene;
  } else {
    throw new Error('无效的场景数据');
  }

  const baseName = scenarioObj.base.endsWith('.json') ? scenarioObj.base : scenarioObj.base + '.json';
  const basePath = join(SCENES_DIR, baseName);
  if (!existsSync(basePath)) throw new Error(`底稿文件未找到：${scenarioObj.base}`);
  const baseData: Record<string, unknown> = JSON.parse(readFileSync(basePath, 'utf8'));
  const patched = applyPatch(baseData, scenarioObj.patch);
  // 出错时的回包 board 是 null，也是一份完整的回包，不能当成「没有 board」再包一层
  const board: Board = 'board' in patched
    ? JSON.parse(JSON.stringify(patched))
    : { board: JSON.parse(JSON.stringify(patched)) };
  return { board, after: scenarioObj.after || [] };
}
