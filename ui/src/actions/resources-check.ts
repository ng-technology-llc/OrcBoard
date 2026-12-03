import { postJSON } from '../api/client';
import type { ApiResourcesCheck } from '../api/gen/actions/resources-check';
import { makeAction } from './types';

export interface ResourcesCheckParams {
  [key: string]: unknown;
}

export const resourcesCheckAction = makeAction<ResourcesCheckParams, ApiResourcesCheck>({
  id: 'resources-check',
  endpoint: '/api/resources/check',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiResourcesCheck>('/api/resources/check', params),
});

export default resourcesCheckAction;
