import { postJSON } from '../api/client';
import type { ApiResourcesClean } from '../api/gen/actions/resources-clean';
import { makeAction } from './types';

export interface ResourcesCleanParams {
  ids: string[];
  check_id?: string;
  checked_at?: number;
  [key: string]: unknown;
}

export const resourcesCleanAction = makeAction<ResourcesCleanParams, ApiResourcesClean>({
  id: 'resources-clean',
  endpoint: '/api/resources/clean',
  localOnly: true,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiResourcesClean>('/api/resources/clean', params),
});

export default resourcesCleanAction;
