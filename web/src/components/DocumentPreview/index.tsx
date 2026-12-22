import { type FC } from 'react';
import { Spin, Alert, Button, Table, Image, Flex } from 'antd';
import {
  ReloadOutlined,
  DownloadOutlined,
  ZoomInOutlined,
  ZoomOutOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import RbMarkdown from '../Markdown';
import TextVirtualList from './TextVirtualList';
import PaginationBar from './PaginationBar';
import { useDocumentPreview } from './useDocumentPreview';
import {
  previewableTypes,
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
  isPptExt,
  isPreviewableExt,
  MAX_PREVIEW_ROWS,
  PDF_MIN_SCALE,
  PDF_MAX_SCALE,
  PPT_MIN_ZOOM,
  PPT_MAX_ZOOM,
  PPT_ZOOM_STEP,
} from './utils';

interface DocumentPreviewProps {
  fileUrl: string;
  fileName?: string;
  fileExt?: string;
  width?: string | number;
  height?: string | number;
  className?: string;
}

const DocumentPreview: FC<DocumentPreviewProps> = ({
  fileUrl,
  fileName,
  fileExt,
  width = '100%',
  height = '600px',
  className = '',
}) => {
  const { t } = useTranslation();
  const {
    ext,
    loading,
    error,
    errorMessage,
    textContent,
    htmlContent,
    excelData,
    csvTruncated,
    pdfContainerRef,
    pdfCanvasRef,
    pdfCurrentPage,
    pdfTotalPages,
    pdfScale,
    handlePdfPageChange,
    handlePdfZoom,
    pptContainerRef,
    pptCurrentPage,
    pptTotalPages,
    pptZoom,
    handlePptPageChange,
    handlePptZoom,
    imageBlobUrl,
    mediaBlobUrl,
    handleRetry,
    handleError,
  } = useDocumentPreview({ fileUrl, fileName, fileExt });

  const handleDownload = () => {
    const link = document.createElement('a');
    link.href = fileUrl;
    link.download = fileName || 'document';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  };

  if (!isPreviewableExt(ext)) {
    return (
      <Flex
        align="center"
        justify="center"
        className={`rb:w-full ${className}`}
        style={{ width, height }}
      >
        <Alert
          className="rb:w-fit rb:max-w-full"
          message={t('knowledgeBase.fileAcceptTip')}
          description={`${t('knowledgeBase.previewableTypes')}${previewableTypes.join(', ')}`}
          type="warning"
          showIcon
        />
      </Flex>
    );
  }

  return (
    <Flex vertical className={`rb:relative ${className}`} style={{ width, height }}>
      {loading && (
        <Flex align="center" justify="center" className="rb:absolute rb:inset-0 rb:bg-gray-50 rb:z-10">
          <Spin size="large" tip={t('knowledgeBase.loadingPreview')}>
            <div className="rb:w-50 rb:h-16" />
          </Spin>
        </Flex>
      )}

      {error && (
        <Flex align="center" justify="center" className="rb:absolute rb:inset-0 rb:bg-gray-50 rb:z-10">
          <Alert
            message={t('knowledgeBase.previewFailed')}
            description={
              <div>
                <p className="rb:mb-2">{t('knowledgeBase.previewFailedDesc')}</p>
                {errorMessage && (
                  <p className="rb:text-sm rb:text-red-600 rb:mb-3">{t('knowledgeBase.errorDetails')}{errorMessage}</p>
                )}
                <p className="rb:text-sm rb:text-gray-600 rb:mb-3">{t('knowledgeBase.possibleReasons')}</p>
                <ul className="rb:list-disc rb:pl-5 rb:text-sm rb:text-gray-600 rb:mb-3">
                  <li>{t('knowledgeBase.fileUrlAccessError')}</li>
                  <li>{t('knowledgeBase.tokenExpired')}</li>
                  <li>{t('knowledgeBase.fileFormatError')}</li>
                  <li>{t('knowledgeBase.networkError')}</li>
                </ul>
                <Flex gap={8} className="rb:mt-4!">
                  <Button icon={<ReloadOutlined />} onClick={handleRetry}>{t('knowledgeBase.retry')}</Button>
                  <Button icon={<DownloadOutlined />} onClick={handleDownload}>{t('knowledgeBase.downloadFile')}</Button>
                </Flex>
              </div>
            }
            type="error"
            showIcon
          />
        </Flex>
      )}

      {/* Image preview */}
      {isImageExt(ext) && !error && !loading && (
        <Flex align="center" justify="center" className="rb:w-full rb:flex-1 rb:overflow-auto rb:bg-gray-50">
          <Image
            src={imageBlobUrl}
            alt={fileName || t('knowledgeBase.imagePreview')}
            style={{ maxWidth: '100%', maxHeight: '100%', objectFit: 'contain' }}
            onError={() => handleError(t('knowledgeBase.imageRenderFailed'))}
          />
        </Flex>
      )}

      {/* Markdown preview */}
      {isMarkdownExt(ext) && !error && !loading && (
        <div className="rb:w-full rb:flex-1 rb:overflow-auto rb:bg-white rb:p-6 rb:rounded rb:border rb:border-gray-200">
          <RbMarkdown content={textContent} />
        </div>
      )}

      {/* HTML preview - sandboxed to prevent scripts from running */}
      {isHtmlExt(ext) && !error && !loading && (
        <iframe
          title={fileName || t('knowledgeBase.documentPreview')}
          srcDoc={textContent}
          sandbox=""
          referrerPolicy="no-referrer"
          className="rb:w-full rb:flex-1 rb:min-h-0 rb:border-0 rb:bg-white"
        />
      )}

      {/* Text / JSON preview - line-by-line virtual scrolling with react-window */}
      {(isTextExt(ext) || isJsonExt(ext)) && !error && !loading && (
        <TextVirtualList content={textContent} />
      )}

      {/* Audio / video preview */}
      {(isAudioExt(ext) || isVideoExt(ext)) && !error && !loading && (
        <Flex align="center" justify="center" className="rb:w-full rb:flex-1 rb:min-h-0 rb:overflow-auto rb:bg-gray-50 rb:p-4">
          {isAudioExt(ext) ? (
            <audio
              key={mediaBlobUrl}
              controls
              src={mediaBlobUrl}
              className="rb:w-full rb:max-w-xl"
              onError={() => handleError(t('knowledgeBase.mediaLoadFailed'))}
            />
          ) : (
            <video
              key={mediaBlobUrl}
              controls
              playsInline
              preload="metadata"
              src={mediaBlobUrl}
              className="rb:max-w-full rb:max-h-full"
              style={{ maxWidth: '100%', maxHeight: '100%' }}
              onError={() => handleError(t('knowledgeBase.mediaLoadFailed'))}
            />
          )}
        </Flex>
      )}

      {/* Word preview */}
      {isWordExt(ext) && ext !== '.doc' && !error && !loading && (
        <div className="rb:w-full rb:flex-1 rb:overflow-auto rb:bg-white rb:p-6 rb:rounded rb:border rb:border-gray-200">
          <div
            className="rb:prose rb:max-w-none"
            dangerouslySetInnerHTML={{ __html: htmlContent }}
          />
        </div>
      )}

      {/* Excel/CSV preview */}
      {isExcelExt(ext) && !error && !loading && (
        <div className="rb:w-full rb:flex-1 rb:overflow-auto rb:bg-white rb:p-4 rb:rounded rb:border rb:border-gray-200">
          {csvTruncated && (
            <div className="rb:mb-3 rb:px-3 rb:py-2 rb:bg-yellow-50 rb:border rb:border-yellow-200 rb:rounded rb:text-sm rb:text-yellow-700">
              {t('knowledgeBase.fileTooLargePreview', { MAX_PREVIEW_ROWS })}
            </div>
          )}
          {excelData.map((sheet, index) => (
            <div key={index} className="rb:mb-6">
              <h3 className="rb:text-lg rb:font-semibold rb:mb-3">{sheet.sheetName}</h3>
              {sheet.data.length > 0 && (
                <Table
                  dataSource={sheet.data.slice(1).map((row, idx) => ({ key: idx, ...row }))}
                  columns={sheet.data[0]?.map((header: any, colIdx: number) => ({
                    title: header || `${t('knowledgeBase.columnPreview')} ${colIdx + 1}`,
                    dataIndex: colIdx,
                    key: colIdx,
                    width: 150,
                  })) || []}
                  pagination={false}
                  scroll={{ x: 'max-content' }}
                  size="small"
                  bordered
                  virtual
                />
              )}
            </div>
          ))}
        </div>
      )}

      {/* PDF preview - with pagination and zoom */}
      {isPdfExt(ext) && !error && (
        <>
          <Flex ref={pdfContainerRef} justify="center" className="rb:w-full rb:flex-1 rb:overflow-auto rb:bg-gray-100 rb:p-4!">
            <canvas ref={pdfCanvasRef} className="rb:shadow-lg" />
          </Flex>
          {!loading && pdfTotalPages > 0 && (
            <PaginationBar
              currentPage={pdfCurrentPage}
              totalPages={pdfTotalPages}
              onPageChange={handlePdfPageChange}
              extraControls={
                <Flex align="center" gap={4} className="rb:ml-4!">
                  <Button
                    size="small"
                    icon={<ZoomOutOutlined />}
                    disabled={pdfScale <= PDF_MIN_SCALE}
                    onClick={() => handlePdfZoom(-0.05)}
                  />
                  <span className="rb:text-sm rb:text-gray-600 rb:min-w-12 rb:text-center">
                    {Math.round(pdfScale * 100)}%
                  </span>
                  <Button
                    size="small"
                    icon={<ZoomInOutlined />}
                    disabled={pdfScale >= PDF_MAX_SCALE}
                    onClick={() => handlePdfZoom(0.05)}
                  />
                </Flex>
              }
            />
          )}
        </>
      )}

      {/* PPT/PPTX preview */}
      {isPptExt(ext) && ext !== '.ppt' && (
        /* Client-side rendering container (@aiden0z/pptx-renderer). Always mounted so the hook effect can access it. */
        <>
          <div
            ref={pptContainerRef}
            className="rb:w-full rb:flex-1 rb:min-h-0 rb:overflow-auto rb:bg-gray-100"
          />
          {!loading && !error && pptTotalPages > 0 && (
            <PaginationBar
              currentPage={pptCurrentPage}
              totalPages={pptTotalPages}
              onPageChange={handlePptPageChange}
              extraControls={
                <Flex align="center" gap={4} className="rb:ml-4!">
                  <Button
                    size="small"
                    icon={<ZoomOutOutlined />}
                    disabled={pptZoom <= PPT_MIN_ZOOM}
                    onClick={() => handlePptZoom(-PPT_ZOOM_STEP)}
                  />
                  <span className="rb:text-sm rb:text-gray-600 rb:min-w-12 rb:text-center">
                    {Math.round(pptZoom * 100)}%
                  </span>
                  <Button
                    size="small"
                    icon={<ZoomInOutlined />}
                    disabled={pptZoom >= PPT_MAX_ZOOM}
                    onClick={() => handlePptZoom(PPT_ZOOM_STEP)}
                  />
                </Flex>
              }
            />
          )}
        </>
      )}
    </Flex>
  );
};

export default DocumentPreview;
