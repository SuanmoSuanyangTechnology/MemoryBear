/**
 * Icon used for a model type (also the fallback emblem when no brand icon exists).
 */

import {
  AppstoreOutlined,
  BlockOutlined,
  FontSizeOutlined,
  PictureOutlined,
  ShareAltOutlined,
  SortDescendingOutlined,
  SoundOutlined,
  VideoCameraOutlined,
} from '@ant-design/icons';
import type { ComponentType } from 'react';

const TYPE_ICONS: Record<string, ComponentType> = {
  all: AppstoreOutlined,
  omni: BlockOutlined,
  multimodal: BlockOutlined,
  llm: FontSizeOutlined,
  image: PictureOutlined,
  vision: PictureOutlined,
  video: VideoCameraOutlined,
  asr: SoundOutlined,
  audio: SoundOutlined,
  embedding: ShareAltOutlined,
  rerank: SortDescendingOutlined,
};

interface ModelTypeIconProps {
  type?: string;
}

const ModelTypeIcon = ({ type }: ModelTypeIconProps) => {
  const Icon = TYPE_ICONS[String(type || '').toLowerCase()] || AppstoreOutlined;
  return <Icon />;
};

export default ModelTypeIcon;
