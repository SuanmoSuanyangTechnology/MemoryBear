/*
 * @Description: DocumentPreview state and per-file-type loading logic
 */
import { useState, useEffect, useRef, useCallback } from 'react';
import mammoth from 'mammoth';
import * as XLSX from 'xlsx';
import * as pdfjsLib from 'pdfjs-dist';
import {
  parseZip,
  buildPresentation,
  renderSlide,
  RECOMMENDED_ZIP_LIMITS,
  type SlideHandle,
  type PresentationData,
} from '@aiden0z/pptx-renderer';
import { useTranslation } from 'react-i18next';

import { cookieUtils } from '@/utils/request';
import {
  getFileExtension,
  isTextExt,
  isMarkdownExt,
  isHtmlExt,
  isJsonExt,
  isAudioExt,
  isVideoExt,
  isImageExt,
  isPdfExt,
  isWordExt,
  isExcelExt,
  isCsvExt,
  isPptExt,
  getRequestUrl,
  fetchFileBuffer,
  fetchFileBufferWithLimit,
  IMAGE_MIME_MAP,
  AUDIO_MIME_MAP,
  VIDEO_MIME_MAP,
  CSV_PREVIEW_SIZE,
  MAX_PREVIEW_ROWS,
  PDF_MIN_SCALE,
  PDF_MAX_SCALE,
  PPT_MIN_ZOOM,
  PPT_MAX_ZOOM,
} from './utils';

// Configure the pdf.js worker via CDN to avoid Vite bundling dynamic import issues
pdfjsLib.GlobalWorkerOptions.workerSrc = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.10.38/pdf.worker.min.mjs';

// pdf.js v5 assets for @aiden0z/pptx-renderer's EMF/SmartArt PDF-preview fallback
const PPTX_PDFJS_MODULE = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/5.4.530/pdf.min.mjs';
const PPTX_PDFJS_WORKER = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/5.4.530/pdf.worker.min.mjs';
// Number of PPT slides stacked vertically on one preview page
const PPT_SLIDES_PER_PAGE = 2;
const PPT_PAGE_PADDING = 16;
const PPT_SLIDE_GAP = 16;
// Legacy .ppt/.doc have no client-side preview path; briefly show loading before the failure prompt.
const LEGACY_OFFICE_PREVIEW_DELAY = 800;

interface UseDocumentPreviewParams {
  fileUrl: string;
  fileName?: string;
  fileExt?: string;
}

export const useDocumentPreview = ({ fileUrl, fileName, fileExt }: UseDocumentPreviewParams) => {
  const { t } = useTranslation();
  const ext = getFileExtension(fileExt, fileName, fileUrl);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string>('');
  const [textContent, setTextContent] = useState<string>('');
  const [htmlContent, setHtmlContent] = useState<string>('');
  const [excelData, setExcelData] = useState<{ sheetName: string; data: any[][] }[]>([]);
  const [csvTruncated, setCsvTruncated] = useState(false);

  // PDF state
  const [pdfDoc, setPdfDoc] = useState<pdfjsLib.PDFDocumentProxy | null>(null);
  const [pdfCurrentPage, setPdfCurrentPage] = useState(1);
  const [pdfTotalPages, setPdfTotalPages] = useState(0);
  const [pdfScale, setPdfScale] = useState(1);
  const pdfContainerRef = useRef<HTMLElement>(null);
  const pdfCanvasRef = useRef<HTMLCanvasElement>(null);
  const pdfRenderingRef = useRef(false);
  const pdfRenderQueueRef = useRef<{ doc: pdfjsLib.PDFDocumentProxy; pageNum: number; scale: number } | null>(null);
  const pdfLastRenderRef = useRef<{ doc: pdfjsLib.PDFDocumentProxy; pageNum: number; scale: number } | null>(null);
  const pdfUserZoomedRef = useRef(false);

  // PPT state
  const pptContainerRef = useRef<HTMLDivElement>(null);
  const pptPresentationRef = useRef<PresentationData | null>(null);
  const pptHandlesRef = useRef<SlideHandle[]>([]);
  const pptCurrentPageRef = useRef(1);
  const pptRenderKeyRef = useRef('');
  const pptZoomRef = useRef(1);
  const legacyPreviewLoadTokenRef = useRef(0);
  const [pptCurrentPage, setPptCurrentPage] = useState(1);
  const [pptTotalPages, setPptTotalPages] = useState(0);
  const [pptZoom, setPptZoom] = useState(1);

  // Image / media state
  const [imageBlobUrl, setImageBlobUrl] = useState<string>('');
  const [mediaBlobUrl, setMediaBlobUrl] = useState<string>('');
  const mediaBlobUrlRef = useRef<string>('');

  const revokeMediaBlobUrl = () => {
    if (!mediaBlobUrlRef.current) return;
    URL.revokeObjectURL(mediaBlobUrlRef.current);
    mediaBlobUrlRef.current = '';
  };

  const handleError = (msg?: string) => {
    setLoading(false);
    setError(true);
    if (msg) setErrorMessage(msg);
  };

  // ========== PDF rendering ==========
  /** Calculate the fit-width scale from the preview container's available width. */
  const getPdfFitScale = useCallback(async (doc: pdfjsLib.PDFDocumentProxy, pageNum: number) => {
    const container = pdfContainerRef.current;
    if (!container) return 1;
    const page = await doc.getPage(pageNum);
    const baseViewport = page.getViewport({ scale: 1 });
    if (!baseViewport.width) return 1;
    const styles = window.getComputedStyle(container);
    const horizontalPadding = (parseFloat(styles.paddingLeft) || 0) + (parseFloat(styles.paddingRight) || 0);
    const maxWidth = container.clientWidth - horizontalPadding;
    if (maxWidth <= 0) return 1;
    return Math.min(PDF_MAX_SCALE, Math.max(PDF_MIN_SCALE, maxWidth / baseViewport.width));
  }, []);

  const renderPdfPage = useCallback(async (doc: pdfjsLib.PDFDocumentProxy, pageNum: number, scale: number) => {
    const last = pdfLastRenderRef.current;
    if (!pdfRenderingRef.current && last && last.doc === doc && last.pageNum === pageNum && last.scale === scale) {
      return;
    }
    pdfRenderQueueRef.current = { doc, pageNum, scale };
    if (pdfRenderingRef.current) return;
    pdfRenderingRef.current = true;
    try {
      while (pdfRenderQueueRef.current) {
        const request = pdfRenderQueueRef.current;
        pdfRenderQueueRef.current = null;
        const lastRendered = pdfLastRenderRef.current;
        if (lastRendered && lastRendered.doc === request.doc && lastRendered.pageNum === request.pageNum && lastRendered.scale === request.scale) {
          continue;
        }
        const page = await request.doc.getPage(request.pageNum);
        const viewport = page.getViewport({ scale: request.scale });
        const canvas = pdfCanvasRef.current;
        if (!canvas) continue;
        const context = canvas.getContext('2d');
        if (!context) continue;

        const dpr = window.devicePixelRatio || 1;
        canvas.width = Math.floor(viewport.width * dpr);
        canvas.height = Math.floor(viewport.height * dpr);
        canvas.style.width = `${viewport.width}px`;
        canvas.style.height = `${viewport.height}px`;
        context.setTransform(dpr, 0, 0, dpr, 0, 0);

        await page.render({ canvasContext: context, viewport }).promise;
        pdfLastRenderRef.current = request;
      }
    } finally {
      pdfRenderingRef.current = false;
    }
  }, []);

  const loadPdfFile = useCallback(async () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    pdfUserZoomedRef.current = false;
    pdfRenderQueueRef.current = null;
    pdfLastRenderRef.current = null;
    try {
      const arrayBuffer = await fetchFileBuffer(fileUrl);
      const doc = await pdfjsLib.getDocument({ data: arrayBuffer }).promise;
      // Fit the PDF page width to the preview container by default
      const fitScale = await getPdfFitScale(doc, 1);
      setPdfDoc(doc);
      setPdfTotalPages(doc.numPages);
      setPdfCurrentPage(1);
      setPdfScale(fitScale);
      await renderPdfPage(doc, 1, fitScale);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load PDF file:', err);
      handleError(err.message || t('knowledgeBase.pdfLoadFailed'));
    }
  }, [fileUrl, getPdfFitScale, renderPdfPage, t]);

  const handlePdfPageChange = async (page: number) => {
    if (!pdfDoc || page < 1 || page > pdfTotalPages) return;
    let targetScale = pdfScale;
    if (!pdfUserZoomedRef.current) {
      targetScale = await getPdfFitScale(pdfDoc, page);
    }
    setPdfCurrentPage(page);
    setPdfScale(targetScale);
  };

  const handlePdfZoom = (delta: number) => {
    pdfUserZoomedRef.current = true;
    setPdfScale((prev) => Math.max(PDF_MIN_SCALE, Math.min(PDF_MAX_SCALE, prev + delta)));
  };

  // ========== PPT/PPTX preview (render the OOXML file client-side with @aiden0z/pptx-renderer) ==========
  /** Dispose rendered slides and clear the preview container. */
  const clearPptPage = useCallback(() => {
    pptHandlesRef.current.forEach((handle) => handle.dispose());
    pptHandlesRef.current = [];
    pptRenderKeyRef.current = '';
    const container = pptContainerRef.current;
    if (container) container.replaceChildren();
  }, []);

  /** Render the two slides belonging to the current page, stacked vertically and fitted to the container. */
  const renderPptPage = useCallback((pageParam?: number) => {
    const presentation = pptPresentationRef.current;
    const container = pptContainerRef.current;
    if (!presentation || !container) return;

    const page = pageParam ?? pptCurrentPageRef.current;
    const startIndex = (page - 1) * PPT_SLIDES_PER_PAGE;
    const slideIndices: number[] = [];
    for (let offset = 0; offset < PPT_SLIDES_PER_PAGE; offset++) {
      if (presentation.slides[startIndex + offset]) {
        slideIndices.push(startIndex + offset);
      }
    }
    if (slideIndices.length === 0) {
      clearPptPage();
      return;
    }

    // Use the border-box size rather than clientWidth/clientHeight so scrollbars
    // appearing or disappearing never change the fit calculation (prevents flicker).
    const rect = container.getBoundingClientRect();
    const availableWidth = Math.floor(rect.width) - PPT_PAGE_PADDING * 2;
    const availableHeight = Math.floor(rect.height) - PPT_PAGE_PADDING * 2;
    if (availableWidth <= 0 || availableHeight <= 0) return;

    const zoom = pptZoomRef.current;
    const renderKey = `${page}:${availableWidth}x${availableHeight}:${presentation.slides.length}:${zoom}`;
    if (renderKey === pptRenderKeyRef.current) return;

    const gapTotal = PPT_SLIDE_GAP * (slideIndices.length - 1);
    const maxHeightPerSlide = (availableHeight - gapTotal) / slideIndices.length;
    if (maxHeightPerSlide <= 0) return;
    // Fit the slides to the available area first (1px slack avoids scrollbars at 100%),
    // then apply the user zoom multiplier.
    const fitScale = Math.min(
      Math.max(1, availableWidth - 1) / presentation.width,
      Math.max(1, maxHeightPerSlide - 1) / presentation.height,
    );
    const scale = fitScale * zoom;
    if (!Number.isFinite(scale) || scale <= 0) return;

    clearPptPage();
    pptRenderKeyRef.current = renderKey;

    const pageElement = document.createElement('div');
    pageElement.style.cssText = `
      min-width: 100%;
      width: max-content;
      min-height: 100%;
      box-sizing: border-box;
      padding: ${PPT_PAGE_PADDING}px;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: ${PPT_SLIDE_GAP}px;
    `;

    const slideWidth = presentation.width * scale;
    const slideHeight = presentation.height * scale;

    slideIndices.forEach((slideIndex) => {
      const frame = document.createElement('div');
      frame.style.cssText = `
        width: ${slideWidth}px;
        height: ${slideHeight}px;
        flex-shrink: 0;
        position: relative;
        overflow: hidden;
        background: #FFFFFF;
        box-shadow: 0 2px 8px rgba(0, 0, 0, 0.15);
      `;

      try {
        const handle = renderSlide(presentation, presentation.slides[slideIndex], {
          // Optional: render EMF/SmartArt images that embed a PDF preview.
          pdfjs: { moduleUrl: PPTX_PDFJS_MODULE, workerUrl: PPTX_PDFJS_WORKER },
          onNodeError: (nodeId, nodeError) => {
            console.error(`Failed to render PPT slide ${slideIndex + 1} node ${nodeId}:`, nodeError);
          },
          onNavigate: ({ slideIndex: targetIndex, url }) => {
            if (targetIndex !== undefined && pptPresentationRef.current) {
              const targetPage = Math.floor(targetIndex / PPT_SLIDES_PER_PAGE) + 1;
              if (targetPage !== pptCurrentPageRef.current) {
                pptCurrentPageRef.current = targetPage;
                setPptCurrentPage(targetPage);
              }
            } else if (url) {
              window.open(url, '_blank', 'noopener,noreferrer');
            }
          },
        });
        handle.element.style.transform = `scale(${scale})`;
        handle.element.style.transformOrigin = 'top left';
        frame.appendChild(handle.element);
        pptHandlesRef.current.push(handle);
        void handle.ready.catch((err) => {
          console.error(`Failed to prepare PPT slide ${slideIndex + 1}:`, err);
        });
      } catch (err) {
        console.error(`Failed to render PPT slide ${slideIndex + 1}:`, err);
        frame.style.background = '#FFF3F3';
        frame.style.border = '2px dashed #FF6B6B';
        frame.style.color = '#CC0000';
        frame.style.boxSizing = 'border-box';
        frame.style.padding = '12px';
        frame.style.fontSize = '14px';
        frame.textContent = `Slide ${slideIndex + 1}: Render Error`;
      }

      pageElement.appendChild(frame);
    });

    container.appendChild(pageElement);
  }, [clearPptPage]);

  const loadPptFile = useCallback(async () => {
    const loadToken = ++legacyPreviewLoadTokenRef.current;
    setLoading(true);
    setError(false);
    setErrorMessage('');
    clearPptPage();
    pptPresentationRef.current = null;
    pptCurrentPageRef.current = 1;
    pptZoomRef.current = 1;
    setPptZoom(1);
    try {
      // The renderer only supports the OOXML .pptx format; legacy .ppt
      // shows the loading state briefly, then the standard preview-failed alert.
      if (ext === '.ppt') {
        await new Promise((resolve) => window.setTimeout(resolve, LEGACY_OFFICE_PREVIEW_DELAY));
        if (legacyPreviewLoadTokenRef.current === loadToken) {
          handleError();
        }
        return;
      }
      const arrayBuffer = await fetchFileBuffer(fileUrl);
      const container = pptContainerRef.current;
      if (!container) {
        handleError(t('knowledgeBase.pptLoadFailedDesc'));
        return;
      }
      const files = await parseZip(arrayBuffer, RECOMMENDED_ZIP_LIMITS);
      const presentation = buildPresentation(files);
      pptPresentationRef.current = presentation;
      const totalPages = Math.max(1, Math.ceil(presentation.slides.length / PPT_SLIDES_PER_PAGE));
      setPptTotalPages(totalPages);
      setPptCurrentPage(1);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load PPT file:', err);
      handleError(err.message || t('knowledgeBase.pptLoadFailedDesc'));
    }
  }, [fileUrl, ext, t, clearPptPage]);

  const handlePptPageChange = (page: number) => {
    if (!pptPresentationRef.current || page < 1 || page > pptTotalPages) return;
    pptCurrentPageRef.current = page;
    setPptCurrentPage(page);
  };

  const handlePptZoom = (delta: number) => {
    const nextZoom = Number(Math.max(PPT_MIN_ZOOM, Math.min(PPT_MAX_ZOOM, pptZoomRef.current + delta)).toFixed(2));
    if (nextZoom === pptZoomRef.current) return;
    pptZoomRef.current = nextZoom;
    setPptZoom(nextZoom);
  };

  // ========== Image loading ==========
  const loadImageFile = async () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    try {
      const arrayBuffer = await fetchFileBuffer(fileUrl);
      const mimeExt = ext.replace('.', '');
      const blob = new Blob([arrayBuffer], { type: IMAGE_MIME_MAP[mimeExt] || 'image/png' });
      const url = URL.createObjectURL(blob);
      setImageBlobUrl(url);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load image file:', err);
      handleError(err.message || t('knowledgeBase.imageLoadFailed'));
    }
  };

  // ========== Media loading (audio/video) ==========
  const loadMediaFile = async () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    revokeMediaBlobUrl();
    try {
      const arrayBuffer = await fetchFileBuffer(fileUrl);
      const mimeKey = ext.replace('.', '');
      const mimeType = (isAudioExt(ext) ? AUDIO_MIME_MAP[mimeKey] : VIDEO_MIME_MAP[mimeKey]) || 'application/octet-stream';
      const blob = new Blob([arrayBuffer], { type: mimeType });
      const url = URL.createObjectURL(blob);
      mediaBlobUrlRef.current = url;
      setMediaBlobUrl(url);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load media file:', err);
      handleError(err.message || t('knowledgeBase.mediaLoadFailed'));
    }
  };

  // ========== Text/Word/Excel loading ==========
  const loadTextFile = async () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    try {
      const requestUrl = getRequestUrl(fileUrl);
      const response = await fetch(requestUrl, {
        credentials: 'include',
        headers: {
          'Authorization': `Bearer ${cookieUtils.get('authToken') || ''}`,
        },
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}: ${response.statusText}`);
      const contentType = response.headers.get('Content-Type') || '';
      if (contentType.startsWith('image/')) {
        handleError(t('knowledgeBase.imagePreviewFailedDesc'));
        return;
      }
      let text = await response.text();
      if (text.startsWith('\x89PNG') || text.startsWith('�PNG')) {
        handleError(t('knowledgeBase.imagePreviewFailed'));
        return;
      }
      // Pretty-print valid JSON for readability; keep raw text as fallback.
      if (ext === '.json') {
        try {
          text = JSON.stringify(JSON.parse(text), null, 2);
        } catch {
          // Keep the original text when the file is not valid JSON.
        }
      }
      setTextContent(text);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load text file:', err);
      handleError(err.message || t('knowledgeBase.textPreviewFailed'));
    }
  };

  const loadWordFile = async () => {
    const loadToken = ++legacyPreviewLoadTokenRef.current;
    setLoading(true);
    setError(false);
    setErrorMessage('');
    try {
      // mammoth does not support legacy binary .doc; show the standard preview-failed alert after loading.
      if (ext === '.doc') {
        setHtmlContent('');
        await new Promise((resolve) => window.setTimeout(resolve, LEGACY_OFFICE_PREVIEW_DELAY));
        if (legacyPreviewLoadTokenRef.current === loadToken) {
          handleError();
        }
        return;
      }
      const arrayBuffer = await fetchFileBuffer(fileUrl);
      // Validate that it is a valid docx (ZIP format, first two bytes are PK)
      const header = new Uint8Array(arrayBuffer.slice(0, 4));
      if (header[0] !== 0x50 || header[1] !== 0x4B) {
        // Not a ZIP/docx format, likely an HTML error page or JSON response
        const text = new TextDecoder().decode(arrayBuffer.slice(0, 200));
        throw new Error(`File content is not a valid docx format: ${text.substring(0, 100)}`);
      }
      const result = await mammoth.convertToHtml({ arrayBuffer });
      setHtmlContent(result.value);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load Word file:', err);
      handleError(err.message || t('knowledgeBase.wordPreviewFailed'));
    }
  };

  const loadExcelFile = async () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    setCsvTruncated(false);
    try {
      // CSV files may need encoding handling (possibly GBK/GB2312), and large files only take the first 1MB
      if (isCsvExt(ext)) {
        let arrayBuffer: ArrayBuffer;
        let truncated = false;
        try {
          // First try a Range request to fetch only the first 1MB
          arrayBuffer = await fetchFileBufferWithLimit(fileUrl, CSV_PREVIEW_SIZE);
          // If the returned data equals the size limit exactly, it may have been truncated
          if (arrayBuffer.byteLength >= CSV_PREVIEW_SIZE) {
            truncated = true;
          }
        } catch {
          // When Range requests are unsupported, fetch the whole file and truncate
          const fullBuffer = await fetchFileBuffer(fileUrl);
          if (fullBuffer.byteLength > CSV_PREVIEW_SIZE) {
            arrayBuffer = fullBuffer.slice(0, CSV_PREVIEW_SIZE);
            truncated = true;
          } else {
            arrayBuffer = fullBuffer;
          }
        }

        let csvText: string;
        const utf8Text = new TextDecoder('utf-8').decode(arrayBuffer);
        if (utf8Text.includes('\uFFFD') || /[\x80-\xff]/.test(utf8Text.slice(0, 200))) {
          try {
            csvText = new TextDecoder('gbk').decode(arrayBuffer);
          } catch {
            csvText = utf8Text;
          }
        } else {
          csvText = utf8Text;
        }

        // If truncated, drop the last incomplete row of data
        if (truncated) {
          const lastNewline = csvText.lastIndexOf('\n');
          if (lastNewline > 0) {
            csvText = csvText.substring(0, lastNewline);
          }
        }

        const workbook = XLSX.read(csvText, { type: 'string' });
        const sheets = workbook.SheetNames.map(sheetName => {
          const worksheet = workbook.Sheets[sheetName];
          let data = XLSX.utils.sheet_to_json(worksheet, { header: 1 }) as any[][];
          // Limit the maximum number of rows
          if (data.length > MAX_PREVIEW_ROWS + 1) {
            data = data.slice(0, MAX_PREVIEW_ROWS + 1); // +1 keeps the header row
            truncated = true;
          }
          return { sheetName, data };
        });
        setCsvTruncated(truncated);
        setExcelData(sheets);
        setLoading(false);
        return;
      }

      const arrayBuffer = await fetchFileBuffer(fileUrl);
      const workbook = XLSX.read(arrayBuffer, { type: 'array' });
      const sheets = workbook.SheetNames.map((sheetName: string) => {
        const worksheet = workbook.Sheets[sheetName];
        const data = XLSX.utils.sheet_to_json(worksheet, { header: 1 }) as any[][];
        return { sheetName, data };
      });
      setExcelData(sheets);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load Excel file:', err);
      handleError(err.message || t('knowledgeBase.excelPreviewFailed'));
    }
  };

  const loadByType = () => {
    if (isTextExt(ext) || isMarkdownExt(ext) || isHtmlExt(ext) || isJsonExt(ext)) loadTextFile();
    else if (isWordExt(ext)) loadWordFile();
    else if (isExcelExt(ext)) loadExcelFile();
    else if (isPdfExt(ext)) loadPdfFile();
    else if (isPptExt(ext)) loadPptFile();
    else if (isImageExt(ext)) loadImageFile();
    else if (isAudioExt(ext) || isVideoExt(ext)) loadMediaFile();
  };

  const handleRetry = () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    loadByType();
  };

  useEffect(() => {
    loadByType();
    return () => {
      legacyPreviewLoadTokenRef.current += 1;
      revokeMediaBlobUrl();
    };
  }, [fileUrl]);

  // Re-render after PDF page change or zoom
  useEffect(() => {
    if (pdfDoc && isPdfExt(ext)) {
      renderPdfPage(pdfDoc, pdfCurrentPage, pdfScale).catch((err) => {
        console.error('Failed to render PDF page:', err);
      });
    }
  }, [pdfCurrentPage, pdfScale, pdfDoc, ext, renderPdfPage]);

  // Keep the PDF page fitted to the container width on resize unless the user manually zoomed
  useEffect(() => {
    if (!pdfDoc || !isPdfExt(ext) || loading || error) return;
    const container = pdfContainerRef.current;
    if (!container) return;
    let cancelled = false;

    const syncFitScale = async () => {
      if (pdfUserZoomedRef.current) return;
      const fitScale = await getPdfFitScale(pdfDoc, pdfCurrentPage);
      if (!cancelled) {
        setPdfScale((prev) => (Math.abs(prev - fitScale) < 0.001 ? prev : fitScale));
      }
    };

    void syncFitScale();
    if (typeof ResizeObserver === 'undefined') {
      return () => { cancelled = true; };
    }
    const observer = new ResizeObserver(() => {
      void syncFitScale();
    });
    observer.observe(container);
    return () => {
      cancelled = true;
      observer.disconnect();
    };
  }, [pdfDoc, pdfCurrentPage, loading, error, ext, getPdfFitScale]);

  // Render the current PPT page (two slides stacked vertically) when data/page changes
  useEffect(() => {
    if (!isPptExt(ext) || ext === '.ppt' || loading || error) return;
    if (!pptPresentationRef.current) return;
    renderPptPage(pptCurrentPage);
  }, [pptCurrentPage, pptZoom, loading, error, ext, renderPptPage]);

  // Dispose PPT slide handles on unmount or when leaving PPT preview (no resize re-rendering)
  useEffect(() => {
    if (!isPptExt(ext) || ext === '.ppt') return;
    return () => {
      pptHandlesRef.current.forEach((handle) => handle.dispose());
      pptHandlesRef.current = [];
      pptRenderKeyRef.current = '';
    };
  }, [ext]);

  return {
    ext,
    loading,
    error,
    errorMessage,
    textContent,
    htmlContent,
    excelData,
    csvTruncated,
    // PDF
    pdfContainerRef,
    pdfCanvasRef,
    pdfCurrentPage,
    pdfTotalPages,
    pdfScale,
    handlePdfPageChange,
    handlePdfZoom,
    // PPT
    pptContainerRef,
    pptCurrentPage,
    pptTotalPages,
    pptZoom,
    handlePptPageChange,
    handlePptZoom,
    // Image / media
    imageBlobUrl,
    mediaBlobUrl,
    // Common
    handleRetry,
    handleError,
  };
};
