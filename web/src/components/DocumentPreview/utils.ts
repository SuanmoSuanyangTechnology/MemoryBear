/*
 * @Description: DocumentPreview 纯工具函数与常量
 */
import { cookieUtils } from '@/utils/request';

// 支持预览的文件类型
export const previewableTypes = [
  '.pdf', '.txt', '.md', '.markdown', '.csv',
  '.html', '.htm', '.json', '.jsonl', '.ldjson',
  '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp',
  '.doc', '.docx', '.xls', '.xlsx',
  '.ppt', '.pptx',
  '.mp3', '.wav', '.mp4', '.mov',
];

// CSV 预览大小限制：1MB
export const CSV_PREVIEW_SIZE = 1 * 1024 * 1024;
// 最大预览行数
export const MAX_PREVIEW_ROWS = 500;
// PDF 缩放范围
export const PDF_MIN_SCALE = 0.1;
export const PDF_MAX_SCALE = 3;
// PPT 缩放范围与步进（1 = 自适应页面大小）
export const PPT_MIN_ZOOM = 0.5;
export const PPT_MAX_ZOOM = 3;
export const PPT_ZOOM_STEP = 0.1;

const IMAGE_EXTS = ['.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'];

// 图片扩展名到 MIME 类型的映射
export const IMAGE_MIME_MAP: Record<string, string> = {
  jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png',
  gif: 'image/gif', bmp: 'image/bmp', webp: 'image/webp', svg: 'image/svg+xml',
};

// 音视频扩展名到 MIME 类型的映射
export const AUDIO_MIME_MAP: Record<string, string> = {
  mp3: 'audio/mpeg',
  wav: 'audio/wav',
};
export const VIDEO_MIME_MAP: Record<string, string> = {
  mp4: 'video/mp4',
  mov: 'video/quicktime',
};

// 根据 fileExt / fileName / fileUrl 解析出规范化的小写扩展名（带点）
export const getFileExtension = (fileExt?: string, fileName?: string, fileUrl?: string): string => {
  if (fileExt) {
    return fileExt.toLowerCase().startsWith('.') ? fileExt.toLowerCase() : `.${fileExt.toLowerCase()}`;
  }
  const name = fileName || fileUrl || '';
  const match = name.match(/\.([^.]+)$/);
  return match ? `.${match[1].toLowerCase()}` : '';
};

export const isTextExt = (ext: string) => ext === '.txt';
export const isMarkdownExt = (ext: string) => ['.md', '.markdown'].includes(ext);
export const isHtmlExt = (ext: string) => ['.html', '.htm'].includes(ext);
export const isJsonExt = (ext: string) => ['.json', '.jsonl', '.ldjson'].includes(ext);
export const isAudioExt = (ext: string) => ['.mp3', '.wav'].includes(ext);
export const isVideoExt = (ext: string) => ['.mp4', '.mov'].includes(ext);
export const isImageExt = (ext: string) => IMAGE_EXTS.includes(ext);
export const isPdfExt = (ext: string) => ext === '.pdf';
export const isWordExt = (ext: string) => ['.doc', '.docx'].includes(ext);
export const isExcelExt = (ext: string) => ['.xls', '.xlsx', '.csv'].includes(ext);
export const isCsvExt = (ext: string) => ext === '.csv';
export const isPptExt = (ext: string) => ['.ppt', '.pptx'].includes(ext);
export const isPreviewableExt = (ext: string) => previewableTypes.includes(ext);

export const getRequestUrl = (url: string): string => {
  if (url.includes('devapi.mem.redbearai.com')) {
    const parsed = new URL(url);
    return parsed.pathname;
  }
  return url;
};

export const fetchFileBuffer = async (url: string): Promise<ArrayBuffer> => {
  const requestUrl = getRequestUrl(url);
  const response = await fetch(requestUrl, {
    credentials: 'include',
    headers: {
      'Authorization': `Bearer ${cookieUtils.get('authToken') || ''}`,
    },
  });
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  }
  return response.arrayBuffer();
};

export const fetchFileBufferWithLimit = async (url: string, maxBytes?: number): Promise<ArrayBuffer> => {
  const requestUrl = getRequestUrl(url);
  const headers: Record<string, string> = {
    'Authorization': `Bearer ${cookieUtils.get('authToken') || ''}`,
  };
  if (maxBytes) {
    headers['Range'] = `bytes=0-${maxBytes - 1}`;
  }
  const response = await fetch(requestUrl, {
    credentials: 'include',
    headers,
  });
  if (!response.ok && response.status !== 206) {
    throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  }
  return response.arrayBuffer();
};
