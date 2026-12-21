/*
 * @Description: DocumentPreview state and per-file-type loading logic
 */
import { useState, useEffect, useRef, useCallback } from 'react';
import mammoth from 'mammoth';
import * as XLSX from 'xlsx';
import * as pdfjsLib from 'pdfjs-dist';
import { PptxViewer, RECOMMENDED_ZIP_LIMITS } from '@aiden0z/pptx-renderer';
import { useTranslation } from 'react-i18next';

import { cookieUtils } from '@/utils/request';
import {
  getFileExtension,
  isTextExt,
  isMarkdownExt,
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
  CSV_PREVIEW_SIZE,
  MAX_PREVIEW_ROWS,
  PDF_MIN_SCALE,
  PDF_MAX_SCALE,
} from './utils';

// Configure the pdf.js worker via CDN to avoid Vite bundling dynamic import issues
pdfjsLib.GlobalWorkerOptions.workerSrc = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.10.38/pdf.worker.min.mjs';

// pdf.js v5 assets for @aiden0z/pptx-renderer's EMF/SmartArt PDF-preview fallback
const PPTX_PDFJS_MODULE = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/5.4.530/pdf.min.mjs';
const PPTX_PDFJS_WORKER = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/5.4.530/pdf.worker.min.mjs';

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
  const pptViewerRef = useRef<PptxViewer | null>(null);
  const [pptCurrentPage, setPptCurrentPage] = useState(1);
  const [pptTotalPages, setPptTotalPages] = useState(0);

  // Image state
  const [imageBlobUrl, setImageBlobUrl] = useState<string>('');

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
  const loadPptFile = useCallback(async () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    try {
      // The renderer only supports the OOXML .pptx format; the legacy binary
      // .ppt format is handled by a download prompt in the component.
      if (ext === '.ppt') {
        setLoading(false);
        return;
      }
      const arrayBuffer = await fetchFileBuffer(fileUrl);
      const container = pptContainerRef.current;
      if (!container) {
        handleError(t('knowledgeBase.pptLoadFailedDesc'));
        return;
      }
      // Clear the previous viewer before opening a new one.
      pptViewerRef.current?.destroy();
      pptViewerRef.current = null;
      container.innerHTML = '';
      const viewer = await PptxViewer.open(arrayBuffer, container, {
        renderMode: 'slide',
        zipLimits: RECOMMENDED_ZIP_LIMITS,
        fitMode: 'contain',
        // Optional: render EMF/SmartArt images that embed a PDF preview.
        pdfjs: { moduleUrl: PPTX_PDFJS_MODULE, workerUrl: PPTX_PDFJS_WORKER },
        onSlideChange: (index) => setPptCurrentPage(index + 1),
      });
      pptViewerRef.current = viewer;
      setPptTotalPages(viewer.slideCount);
      setPptCurrentPage(1);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load PPT file:', err);
      handleError(err.message || t('knowledgeBase.pptLoadFailedDesc'));
    }
  }, [fileUrl, ext, t]);

  const handlePptPageChange = async (page: number) => {
    const viewer = pptViewerRef.current;
    if (!viewer || page < 1 || page > pptTotalPages) return;
    await viewer.goToSlide(page - 1);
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
      const text = await response.text();
      if (text.startsWith('\x89PNG') || text.startsWith('�PNG')) {
        handleError(t('knowledgeBase.imagePreviewFailed'));
        return;
      }
      setTextContent(text);
      setLoading(false);
    } catch (err: any) {
      console.error('Failed to load text file:', err);
      handleError(err.message || t('knowledgeBase.textPreviewFailed'));
    }
  };

  const loadWordFile = async () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    try {
      // mammoth does not support the legacy .doc format, use the Office Online Viewer
      if (ext === '.doc') {
        setHtmlContent('');
        setLoading(false);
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
    if (isTextExt(ext) || isMarkdownExt(ext)) loadTextFile();
    else if (isWordExt(ext)) loadWordFile();
    else if (isExcelExt(ext)) loadExcelFile();
    else if (isPdfExt(ext)) loadPdfFile();
    else if (isPptExt(ext)) loadPptFile();
    else if (isImageExt(ext)) loadImageFile();
  };

  const handleRetry = () => {
    setLoading(true);
    setError(false);
    setErrorMessage('');
    loadByType();
  };

  useEffect(() => {
    loadByType();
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

  // Destroy the PPT viewer on unmount to release resources.
  useEffect(() => {
    return () => {
      pptViewerRef.current?.destroy();
      pptViewerRef.current = null;
    };
  }, []);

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
    handlePptPageChange,
    // Image
    imageBlobUrl,
    // Common
    handleRetry,
    handleError,
  };
};
