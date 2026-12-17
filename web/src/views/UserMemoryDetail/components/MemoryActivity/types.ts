export type ActivityType = 'write' | 'read' | 'engine';

export type ActivityFilter = 'all' | ActivityType;

export type ActivityDateGroup = 'today' | 'yesterday' | 'earlier';

export type MemoryType = 'conversation' | 'dialogue' | 'project_work' | 'learning' | 'decision' | 'important_event';

export type EngineType = 'EXTRACTION' | 'RETRIEVAL' | 'CROSS_MODAL' | 'EMOTION' | 'FORGETTING' | 'REFLECTION' | 'SCENE_SUMMARY' | 'MEMORY_VALUE' | 'PREDICTION' | 'PERSONALITY_ANCHOR' | 'SPATIOTEMPORAL_MEMORY_ANCHORING';

export type SearchMode = 'deep' | 'normal' | 'quick' | 'express' | 'community'
export interface MemoryActivityProps {
  className?: string
  id: string;
}

export interface ActivityRecord {
  id: string
  memory_id: string
  memory_type?: MemoryType
  engine_type?: EngineType;
  name: string
  content: string
  occurred_at: number

  search_mode?: SearchMode;
  query?: string;
}

export interface ActivityQuery {
  end_user_id: string;
  include_engines?: boolean;
  language?: string;
}
