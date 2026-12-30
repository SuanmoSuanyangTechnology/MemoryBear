import type { DocumentStage, DocumentTrace } from '@/views/KnowledgeBase/typesDocumentV1';

export type Position = { origin: number; span: number; now: number };
type Interval = Pick<DocumentStage, 'started_at' | 'ended_at' | 'duration_ms' | 'status'>;

export function stamp(value?: string | null) {
  if (!value) return NaN;
  // Date.parse 只保留毫秒，接口时间戳还包含微秒。
  const fraction = value.match(/\.\d{3}(\d+)/)?.[1];
  return Date.parse(value) + (fraction ? Number('0.' + fraction) : 0);
}

export function traceEnd(trace: DocumentTrace) {
  // 后处理未结束时，入库结束时间只表示主流程结束。
  if (trace.total_duration_ms == null) return null;
  return trace.stages.find(stage => stage.code === 'postprocess')?.ended_at ?? trace.ingest_finished_at;
}

export function range(item: Interval, { origin, span, now }: Position) {
  const start = stamp(item.started_at);
  const end = stamp(item.ended_at);
  const running = ['pending', 'running', 'retry_wait'].includes(item.status);
  // 耗时文本沿用服务端的整数毫秒。所有行直接投影到同一时间轴，保留重叠和空隙。
  let stop = end;
  if (!Number.isFinite(stop)) {
    if (item.duration_ms != null) stop = start + item.duration_ms;
    else if (running) stop = Math.max(start, now);
  }
  if (!Number.isFinite(origin) || !Number.isFinite(start) || !Number.isFinite(stop) || stop < start) {
    return { length: item.duration_ms, bounds: null };
  }
  const length = item.duration_ms ?? stop - start;
  const percent = (time: number) => Math.max(0, Math.min(100, (time - origin) * 100 / span));
  const left = percent(start);
  const right = 100 - percent(stop);
  return { length, bounds: { left, right } };
}
