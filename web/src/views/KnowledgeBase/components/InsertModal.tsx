import { forwardRef, useEffect, useImperativeHandle, useState, type FC } from 'react';
import { App, Button, Flex, Form } from 'antd';
import { useTranslation } from 'react-i18next';
import RbModal from '@/components/RbModal';
import RbMarkdown from '@/components/Markdown';
import './index.css'

/** Adapter so Form.Item can inject `content` / `onContentChange` into RbMarkdown. */
const ChunkMarkdownEditor: FC<{ placeholder: string; content?: string; onContentChange?: (value: string) => void }> = ({
  placeholder,
  content,
  onContentChange,
}) => (
  <RbMarkdown
    content={content ?? ''}
    showHtmlComments
    editable
    rows={6}
    placeholder={placeholder}
    onContentChange={onContentChange}
  />
);

export interface InsertModalRef {
  handleOpen: (
    documentId: string,
    initialContent?: string,
    chunkId?: string,
    parentChunkId?: string,
  ) => void;
  handleClose: () => void;
}

interface InsertModalProps {
  onInsert?: (documentId: string, content: string, chunkId?: string, parentChunkId?: string) => Promise<boolean>;
  onSuccess?: () => void;
}

/** Add/edit a chunk with a plain text editor. QA mode is intentionally not exposed here. */
const InsertModal = forwardRef<InsertModalRef, InsertModalProps>(({ onInsert, onSuccess }, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp()
  const [form] = Form.useForm<{ content: string }>();
  const content = Form.useWatch('content', form) || '';
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [documentId, setDocumentId] = useState<string>('');
  const [initialContent, setInitialContent] = useState<string>('');
  const [chunkId, setChunkId] = useState<string | undefined>(undefined);
  const [isEditMode, setIsEditMode] = useState(false);
  const [parentChunkId, setParentChunkId] = useState<string | undefined>(undefined);

  useEffect(() => {
    if (!visible) return;
    form.resetFields();
    form.setFieldsValue({ content: initialContent });
  }, [visible, initialContent, form]);

  const handleOpen = (
    docId: string,
    initialContentParam?: string,
    chunkIdParam?: string,
    parentChunkIdParam?: string,
  ) => {
    setDocumentId(docId);
    setInitialContent(initialContentParam || '');
    setChunkId(chunkIdParam);
    setParentChunkId(parentChunkIdParam);
    setIsEditMode(!!chunkIdParam);
    setVisible(true);
  };

  const handleClose = () => {
    setVisible(false);
    setInitialContent('');
    setDocumentId('');
    setChunkId(undefined);
    setParentChunkId(undefined);
    setIsEditMode(false);
  };

  const handleOk = async () => {
    let values: { content: string };
    try {
      values = await form.validateFields();
    } catch {
      return;
    }

    const trimmedContent = (values.content || '').trim();

    if (!documentId) {
      message.error(t('knowledgeBase.documentIdRequired'));
      return;
    }

    setLoading(true);
    try {
      if (onInsert) {
        const success = await onInsert(documentId, trimmedContent, chunkId, parentChunkId);
        if (success) {
          message.success(isEditMode ? t('knowledgeBase.updateSuccess') : t('knowledgeBase.insertSuccess'));
          handleClose();
          onSuccess?.();
        }
      }
    } catch (error) {
      console.error('Operation failed:', error);
    } finally {
      setLoading(false);
    }
  };

  // Methods exposed to the parent component
  useImperativeHandle(ref, () => ({
    handleOpen,
    handleClose,
  }));

  return (
    <RbModal
      title={isEditMode ? t('knowledgeBase.editChunk') : t('knowledgeBase.addChunk')}
      open={visible}
      onCancel={handleClose}
      width={640}
      footer={(
        <Flex align="center" justify="flex-end" gap={8}>
          <Button onClick={handleClose}>{t('common.cancel')}</Button>
          <Button
            type="primary"
            loading={loading}
            onClick={handleOk}
          >
            {isEditMode ? t('common.save') : t('common.create')}
          </Button>
        </Flex>
      )}
    >
      {!isEditMode && (
        <p className="rb:mb-3 rb:text-[13px] rb:leading-5 rb:text-[#5B6167]">
          {t('knowledgeBase.chunkHint')}
        </p>
      )}
      <Form form={form} layout="vertical" preserve={false}>
        <Form.Item
          name="content"
          valuePropName="content"
          trigger="onContentChange"
          className="rb:mb-0!"
          rules={[{ required: true, whitespace: true, message: t('knowledgeBase.pleaseEnterContent') }]}
        >
          <ChunkMarkdownEditor placeholder={t('knowledgeBase.chunkContentPlaceholder')} />
        </Form.Item>
      </Form>
      <div className="rb:mt-1 rb:text-right rb:text-[12px] rb:leading-4.5 rb:text-[#86909C]">
        {content.length}
      </div>
    </RbModal>
  );
});

export default InsertModal;
