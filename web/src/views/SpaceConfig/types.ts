/*
 * @Author: ZhaoYing 
 * @Date: 2026-02-03 17:48:06 
 * @Last Modified by:   ZhaoYing 
 * @Last Modified time: 2026-02-03 17:48:06 
 */

export type SpaceModelSlot = 'llm' | 'embedding' | 'rerank' | 'vision' | 'audio' | 'video';

/**
 * Space configuration data
 */
export interface SpaceConfigData {
  /** Config package mode: default recommended package or custom per-model selection */
  is_default_config?: boolean | string;
  llm?: string;
  embedding?: string;
  rerank?: string;
  vision?: string;
  audio?: string;
  video?: string;
  llm_deprecated?: boolean;
  embedding_deprecated?: boolean;
  rerank_deprecated?: boolean;
  vision_deprecated?: boolean;
  audio_deprecated?: boolean;
  video_deprecated?: boolean;
  llm_name?: string | null;
  embedding_name?: string | null;
  rerank_name?: string | null;
  vision_name?: string | null;
  audio_name?: string | null;
  video_name?: string | null;
  
  default_config_updated: boolean;
  default_config_notice: null;
  reembed_job_id: string | null;
}
/**
 * Space config component ref interface
 */
export interface SpaceConfigRef {
  handleOpen: () => void;
}
