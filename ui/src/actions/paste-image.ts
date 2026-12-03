import { postJSON } from '../api/client';
import type { ApiPasteImage } from '../api/gen/actions/paste-image';
import { makeAction } from './types';

export interface PasteImageParams {
  pane: string;
  image_data: string;
  [key: string]: unknown;
}

export const pasteImageAction = makeAction<PasteImageParams, ApiPasteImage>({
  id: 'paste-image',
  endpoint: '/api/paste-image',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiPasteImage>('/api/paste-image', params),
});

export default pasteImageAction;
