import { type FC } from 'react';
import { PromptTuning, type PromptTuningProps } from '@redbear/memory-brick';
import { request } from '@/utils/request';
import { handleSSE } from '@/utils/stream';
import PrivateWrap from '@/components/PrivateWrap';

/** PromptTuning request object: injects SSE streaming capability (used by streaming APIs such as the AI prompt assistant). */
const promptTuningRequest: PromptTuningProps['request'] = {
  ...request,
  stream: handleSSE,
};

/**
 * /prompt-tuning route entry.
 * Renders Prompt Tuning when the private package @redbear/memory-brick is available;
 * otherwise renders nothing (and this menu item is not shown either).
 */
const PromptTuningRoute: FC = () => (
  <PrivateWrap fallback={null}>
    {() => <PromptTuning request={promptTuningRequest} />}
  </PrivateWrap>
);

export default PromptTuningRoute;
