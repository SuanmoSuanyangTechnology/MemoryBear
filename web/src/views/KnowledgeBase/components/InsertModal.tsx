import { forwardRef, useImperativeHandle, useState } from 'react';
import { Tabs, type TabsProps, Flex, App } from 'antd';
import { useTranslation } from 'react-i18next';
import RbModal from '@/components/RbModal';
import RbMarkdown from '@/components/Markdown';
import './index.css'

export interface InsertModalRef {
  handleOpen: (
    documentId: string,
    initialContent?: string,
    chunkId?: string,
    parentChunkId?: string,
    chunkType?: string,
  ) => void;
  handleClose: () => void;
}

interface InsertModalProps {
  onInsert?: (documentId: string, content: string | Record<string, string>, chunkId?: string, parentChunkId?: string) => Promise<boolean>;
  onSuccess?: () => void;
  isParentChildMode?: boolean;
  /** Parser mode, 1 means QA format */
  parserMode?: number;
  /** Default to Q&A mode when adding a new pair (legacy Q&A document) */
  defaultQaMode?: boolean;
}

const InsertModal = forwardRef<InsertModalRef, InsertModalProps>(({ onInsert, onSuccess, isParentChildMode, parserMode = 0, defaultQaMode = false }, ref) => {
  const { t } = useTranslation();
  const { message } = App.useApp()
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [documentId, setDocumentId] = useState<string>('');
  const [content, setContent] = useState<string>('');
  const [chunkId, setChunkId] = useState<string | undefined>(undefined);
  const [isEditMode, setIsEditMode] = useState(false);
  const [activeTab, setActiveTab] = useState<string>('normalMode');
  const [mode, setMode] = useState(0); // 0: normal mode, 1: Q&A mode
  const [editingChunkType, setEditingChunkType] = useState<string | undefined>(undefined);
  const [question, setQuestion] = useState<string>('');
  const [answer, setAnswer] = useState<string>('');
  const [parentChunkId, setParentChunkId] = useState<string | undefined>(undefined);

  const handleOpen = (
    docId: string,
    initialContent?: string,
    chunkIdParam?: string,
    parentChunkId?: string,
    chunkType?: string,
  ) => {
    const editing = !!chunkIdParam || !!initialContent;
    // In edit mode the chunk type locks the editor to a single tab.
    const lockedTab = editing ? (chunkType === 'qa' ? 'qaMode' : 'normalMode') : undefined;
    setDocumentId(docId);
    setContent('');
    setQuestion('');
    setAnswer('');
    setChunkId(chunkIdParam);
    setIsEditMode(editing);
    setEditingChunkType(chunkType);
    setParentChunkId(parentChunkId);
    handleContent(initialContent || '', lockedTab);
    if (lockedTab) {
      setActiveTab(lockedTab);
      setMode(lockedTab === 'qaMode' ? 1 : 0);
    } else if (defaultQaMode && !initialContent) {
      // Legacy Q&A documents default to Q&A mode when adding a new pair.
      setMode(1);
      setActiveTab('qaMode');
    }
    setVisible(true);
  };

  const handleClose = () => {
    setVisible(false);
    setContent('');
    setDocumentId('');
    setChunkId(undefined);
    setIsEditMode(false);
    setEditingChunkType(undefined);
    setActiveTab('normalMode');
    setMode(0);
    setQuestion('');
    setAnswer('');
    setParentChunkId(undefined);
  };

  // Parse a Q&A-formatted chunk into question and answer.
  const parseQAContent = (value: string) => {
    if (!value) return null;
    const qaRegex = /(?:question:|Q:)\s*(.*?)\s*(?:answer:|A:)\s*(.*?)$/s;
    const match = value.match(qaRegex);

    if (match) {
      const question = match[1]?.trim() || '';
      const answer = match[2]?.trim() || '';
      return { question, answer };
    }

    return null;
  };

  const handleContent = (value: string, lockedTab?: 'normalMode' | 'qaMode') => {
    if (value === '') return;
    // QA parsing applies to QA chunks in edit mode and to QA-parser documents in create mode.
    const shouldParseQA = lockedTab === 'qaMode' || (!lockedTab && parserMode === 1);
    const qaContent = shouldParseQA ? parseQAContent(value) : null;
    if (qaContent) {
      setMode(1); // 1: Q&A mode
      setQuestion(qaContent.question);
      setAnswer(qaContent.answer);
      setContent(qaContent.answer); // Keep the original content for submission
    } else {
      setAnswer(value);
      setContent(value);
    }
    if (!lockedTab) {
      setMode(qaContent ? 1 : 0);
      setActiveTab(qaContent ? 'qaMode' : 'normalMode');
    }
  };
  const handleTabsChange = (key: string) => {
    // The tab is fixed by the chunk type while editing; legacy Q&A pairs only allow Q&A mode.
    if (isEditMode) return;
    if (defaultQaMode && key === 'normalMode') return;
    if(key === 'qaMode'){
      setMode(1);
    }else{
      setMode(0);
    }
    setActiveTab(key);
  };
  // Get the current content to submit
  const getCurrentContent = () => {
    if (mode === 1) {
      // return `Q: ${question}\n A: ${answer}`;
      return {
      "question": question?.trim(),
      "answer": answer?.trim()
    }
    }
    return content?.trim();
  };

  const handleOk = async () => {
    const currentContent = getCurrentContent();
    if ((typeof currentContent === 'object' && !currentContent.question && !!currentContent.answer) || (typeof currentContent === 'string' && !currentContent)) {
      message.warning(t('knowledgeBase.pleaseEnterContent'));
      return;
    }

    if (!documentId) {
      message.error(t('knowledgeBase.documentIdRequired'));
      return;
    }

    setLoading(true);
    try {
      if (onInsert) {
        const success = await onInsert(documentId, currentContent, chunkId, parentChunkId);
        if (success) {
          const successMsg = isEditMode 
            ? (t('knowledgeBase.updateSuccess'))
            : (t('knowledgeBase.insertSuccess'));
          message.success(successMsg);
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

  // Build tab items
  const tabItems: TabsProps['items'] = [
      {
      key: 'normalMode',
      label: t('knowledgeBase.normalMode'),
      disabled: defaultQaMode,
      children: (
        // <div className='rb:border rb:border-[#D9D9D9] rb:rounded rb:p-4 rb:min-h-[280px] rb:max-h-[400px] rb:overflow-y-auto rb:bg-white'>
          <RbMarkdown 
            content={content} 
            showHtmlComments={true} 
            editable={true}
            onContentChange={setContent}
          />
        // </div>
      ),
    },
    {
      key: 'qaMode',
      label: t('knowledgeBase.qaMode'),
      disabled: isParentChildMode && !isEditMode,
      children: (
        // Q&A mode editing UI
        <Flex vertical gap={16}>
          <div>
            <div className='rb:w-full rb:font-medium rb:leading-8 rb:mb-2'>{t('knowledgeBase.question')}</div>
            {/* <div className='rb:border rb:border-[#D9D9D9] rb:rounded rb:p-4 rb:min-h-[120px] rb:max-h-[200px] rb:overflow-y-auto rb:bg-white'> */}
              <RbMarkdown 
                content={question} 
                showHtmlComments={true} 
                editable={true}
                onContentChange={setQuestion}
              />
            {/* </div> */}
          </div>
          <div>
            <div className='rb:w-full rb:font-medium rb:leading-8 rb:mb-2'>{t('knowledgeBase.answer')}</div>
            {/* <div className='rb:border rb:border-[#D9D9D9] rb:rounded rb:p-4 rb:min-h-[120px] rb:max-h-[200px] rb:overflow-y-auto rb:bg-white'> */}
              <RbMarkdown 
                content={answer} 
                showHtmlComments={true} 
                editable={true}
                onContentChange={setAnswer}
              />
            {/* </div> */}
          </div>
        </Flex>
      ) 
    }

  ];

  // In edit mode only the mode matching the chunk type is available.
  const visibleTabItems = isEditMode
    ? tabItems.filter(item => item.key === (editingChunkType === 'qa' ? 'qaMode' : 'normalMode'))
    : tabItems;

  return (
    <RbModal
      title={isEditMode 
        ? (t('knowledgeBase.editContent'))
        : (t('knowledgeBase.insertContent'))
      }
      open={visible}
      onCancel={handleClose}
      onOk={handleOk}
      confirmLoading={loading}
      okText={t('common.confirm')}
      cancelText={t('common.cancel')}
      width={600}
    >
      <Tabs
        activeKey={activeTab}
        onChange={handleTabsChange}
        items={visibleTabItems}
      />
    </RbModal>
  );
});

export default InsertModal;