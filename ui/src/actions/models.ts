import { postJSON } from '../api/client';
import type { ApiModels } from '../api/gen/actions/models';
import { makeAction } from './types';

export interface ModelsParams {
  job: string;
  model: string;
  [key: string]: unknown;
}

export const modelsAction = makeAction<ModelsParams, ApiModels>({
  id: 'models',
  endpoint: '/api/models',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiModels>('/api/models', params),
});

export default modelsAction;
