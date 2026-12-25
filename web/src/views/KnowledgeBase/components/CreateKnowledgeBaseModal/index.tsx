/**
 * New "Create Knowledge Base" modal
 *
 * Integrates with the v1 knowledge base API: create via POST /knowledges/v1, edit via PATCH /knowledges/v1/{id}.
 * The form value structure stays isomorphic with the v1 API (V1KnowledgeListItem): name / description / source / embedding_id / llm_id /
 * processing_configuration are written directly via Form.Item nested names, avoiding manual conversion between flat fields and the API structure.
 * Only content_type / rag_enabled / wiki_enabled / qa_enabled are UI helper fields, derived into API fields on submit.
 */
import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { defaultQaConfig, isQaLibrary, type QaActiveTask } from '../../qaTypes';
import { flushSync } from 'react-dom';
import { App, Button, Flex, Form } from 'antd';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { getKnowledgeGraphEntityTypes, knowledgesChunkPolicy } from '@/api/knowledgeBase';
import { getActiveQaImport } from '@/api/qaEntries';
import { createKnowledgeBaseV1, getKnowledgeBaseDetailV1, getKnowledgeConfigurationOptions, patchKnowledgeBaseV1 } from '@/api/knowledgeBaseV1';
import { useKnowledgeOptions } from '../useKnowledgeOptions';
import { OptionsLoading } from '../KnowledgeModelField';
import RbModal from '@/components/RbModal';
import type {
  V1ChunkingConfig,
  V1ConfigurationOptions,
  V1IndexStrategy,
  V1KnowledgeListItem,
  V1Source,
} from '@/views/KnowledgeBase/typesV1';
import { availableId, type KnowledgeModelOptions } from '../../modelOptions';
import { getFieldSection, sectionList } from './constants';
import {
  clearPlainParsingLayout,
  finalizeProcessingConfiguration,
  mergeDeep,
  resolveChunking,
  toFormValues,
} from './formValues';
import {
  AdvancedSection,
  BasicSection,
  ChunkSection,
  ModelsSection,
  MultimodalSection,
  ParsingSection,
} from './Sections';
import QaSection from './QaSection';
import type {
  CreateKbFormValues,
  CreateKnowledgeBaseModalProps,
  CreateKnowledgeBaseModalRef,
  SectionKey,
} from './types';

const CreateKnowledgeBaseModal = forwardRef<
  CreateKnowledgeBaseModalRef,
  CreateKnowledgeBaseModalProps
>(({ refreshTable }, ref) => {
  const { t } = useTranslation();
  const { message: messageApi, modal } = App.useApp();
  const [form] = Form.useForm<CreateKbFormValues>();
  const navigate = useNavigate();
  const watchedContentType = Form.useWatch('content_type', form);
  const initialSettings = useRef('');
  const [dirty, setDirty] = useState(false);
  const [contentReady, setContentReady] = useState(false);
  const [visible, setVisible] = useState(false);
  const [loading, setLoading] = useState(false);
  const [generatingEntityTypes, setGeneratingEntityTypes] = useState(false);
  const [showEntityGenerate, setShowEntityGenerate] = useState(false);
  const [activeSection, setActiveSection] = useState<SectionKey>('basic');
  const [editing, setEditing] = useState<V1KnowledgeListItem | null>(null);
  // 编辑时内容类型由详情数据决定，避免表单 watch 首帧滞后导致配置分组闪动。
  const qa = editing
    ? isQaLibrary(editing.type)
    : (watchedContentType ?? form.getFieldValue('content_type')) === 'qa';
  const [parentId, setParentId] = useState<string | undefined>();
  const [qaTask, setQaTask] = useState<QaActiveTask | null>(null);
  const [isRebuildMode, setIsRebuildMode] = useState(false);
  const [configurationOptions, setConfigurationOptions] = useState<V1ConfigurationOptions | null>(null);
  const { models: customModels, load, failed, reset, retry } = useKnowledgeOptions();
  const [isParentChildMode, setIsParentChildMode] = useState<boolean | null>(null);

  useEffect(() => {
    if (!editing || !qaTask?.task_id) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number;
    const check = () => {
      getActiveQaImport(editing.id, signal)
        .then((next) => {
          if (signal.aborted) return;
          if (!(qaTask.is_reembedding && !next.is_reembedding)) {
            setQaTask(next);
            return;
          }
          return getKnowledgeBaseDetailV1(editing.id).then((latest) => {
            if (signal.aborted) return;
            form.setFieldValue('embedding_id', latest.embedding_id);
            setEditing(latest);
            setQaTask(next);
          });
        })
        .catch(() => {
          if (!signal.aborted) timer = window.setTimeout(check, 2000);
        });
    };
    timer = window.setTimeout(check, 2000);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [editing, form, qaTask]);

  const sections = qa
    ? [...sectionList.filter(({ key }) => key === 'basic' || key === 'models'), { key: 'qa' as const, label: 'knowledgeBase.qaLibrary.config' }]
    : sectionList;

  const handleClose = () => {
    setDirty(false);
    setContentReady(false);
    initialSettings.current = '';
    setVisible(false);
    setLoading(false);
    setGeneratingEntityTypes(false);
    setShowEntityGenerate(false);
    setActiveSection('basic');
    setEditing(null);
    setQaTask(null);
    setParentId(undefined);
    setIsRebuildMode(false);
    setConfigurationOptions(null)
    reset();
    setIsParentChildMode(null)
    form.resetFields();
  };

  const requestClose = () => {
    if (qa && loading) return;
    if (!qa || !dirty) return handleClose();
    modal.confirm({
      title: t('knowledgeBase.qaLibrary.unsaved'),
      content: t('knowledgeBase.qaLibrary.unsavedHint'),
      okText: t('knowledgeBase.qaLibrary.discardOk'),
      cancelText: t('knowledgeBase.qaLibrary.keepEditing'),
      okButtonProps: { danger: true },
      onOk: handleClose,
    });
  };

  const settingsKey = () => JSON.stringify(form.getFieldsValue([
    'content_type', 'name', 'description', 'embedding_id', 'llm_id', 'reranker_id', 'qa_config',
  ]));

  /** Initialize the form with the library upload presets + space default models returned by the API (create mode). */
  const fillCreateDefaults = (options: V1ConfigurationOptions, models: KnowledgeModelOptions) => {
    const defaults = options?.knowledge_defaults;
    if (!defaults) return;
    const pc = clearPlainParsingLayout(mergeDeep(defaults, {}));
    if (!pc.graph?.entity_types?.length) {
      pc.graph = { ...pc.graph, entity_types: [''] };
    }
    const workspaceModels = options?.workspace_models;
    form.setFieldsValue({
      embedding_id: availableId(models.embedding, workspaceModels?.embedding_id),
      llm_id: availableId(models.llm, workspaceModels?.llm_id),
      reranker_id: availableId(models.rerank, workspaceModels?.reranker_id),
      processing_configuration: {
        ...pc,
        multimodal: {
          ...pc.multimodal,
          vision_model_id: availableId(models.vision, workspaceModels?.vision_model_id) ?? availableId(models.vision, pc.multimodal?.vision_model_id),
          audio_model_id: availableId(models.asr, workspaceModels?.audio_model_id) ?? availableId(models.asr, pc.multimodal?.audio_model_id),
          video_model_id: availableId(models.video, workspaceModels?.video_model_id) ?? availableId(models.video, pc.multimodal?.video_model_id),
        },
      },
    } as never);
  };

  const handleOpen = (record?: V1KnowledgeListItem | null, initialSection?: SectionKey, parent?: string, isRebuild?: boolean) => {
    setContentReady(false);
    setEditing(record ?? null);
    setParentId(parent ?? record?.parent_id ?? undefined);
    setActiveSection(initialSection === 'qa' ? 'basic' : initialSection ?? 'basic');
    setIsRebuildMode(Boolean(isRebuild));
    setVisible(true);
    setIsParentChildMode(null);
    load(
      () => Promise.all([
        getKnowledgeConfigurationOptions(),
        record?.id && !isQaLibrary(record.type) ? knowledgesChunkPolicy(record.id).catch(() => null) : null,
        record?.id && isQaLibrary(record.type) ? getActiveQaImport(record.id) : null,
      ]),
      ([options, policy, task], models) => {
        setQaTask(task);
        form.resetFields();
        setConfigurationOptions(options);
        setIsParentChildMode(policy?.parent_child_mode ?? null);
        if (record) {
          form.setFieldsValue(toFormValues(record, options.knowledge_defaults) as never);
        } else {
          fillCreateDefaults(options, models);
          form.setFieldsValue({
            content_type: initialSection === 'qa' ? 'qa' : 'document',
            qa_config: options.qa_defaults ?? defaultQaConfig,
          });
        }
        initialSettings.current = settingsKey();
        setDirty(false);
        setContentReady(true);
      },
    );
  };

  const generateEntityTypes = () => {
    const sceneName = (form.getFieldValue(['processing_configuration', 'graph', 'scene_name']) || '').trim();
    if (!sceneName) {
      messageApi.error(t('knowledgeBase.createModal.describeScenarioRequired'));
      return;
    }
    const llmId = form.getFieldValue('llm_id');
    if (!llmId) {
      messageApi.error(t('knowledgeBase.createModal.selectLlmFirst'));
      return;
    }

    setGeneratingEntityTypes(true);
    getKnowledgeGraphEntityTypes({ scenario: sceneName, llm_id: llmId })
      .then((response) => {
        const str = typeof response === 'string' ? response : '';
        if (str.trim()) {
          const list = str.split(/[,，\n]+/).map((item) => item.trim()).filter(Boolean);
          form.setFieldValue(['processing_configuration', 'graph', 'entity_types'], list.length ? list : ['']);
          messageApi.success(t('knowledgeBase.generateEntityTypesSuccess'));
        } else {
          messageApi.error(t('knowledgeBase.generateEntityTypesFailed'));
        }
      })
      .catch(() => messageApi.error(t('knowledgeBase.generateEntityTypesFailed')))
      .finally(() => setGeneratingEntityTypes(false));
  };

  /** 问答库直接保存，文档库沿用原图谱重建确认。 */
  const performSave = (values: CreateKbFormValues) => {
    setLoading(true);
    const fields = {
      name: values.name!.trim(),
      description: values.description?.trim() || null,
      embedding_id: values.embedding_id ?? null,
      llm_id: values.llm_id ?? null,
      reranker_id: values.reranker_id ?? null,
    };
    const payload = () => {
      if (values.content_type === 'qa') {
        const data = { ...fields, qa_config: values.qa_config ?? defaultQaConfig };
        return editing
          ? patchKnowledgeBaseV1(editing.id, {
              ...data, embedding_id: qaTask?.task_id || data.embedding_id === editing.embedding_id ? undefined : data.embedding_id,
            })
          : createKnowledgeBaseV1({ ...data, type: 'qa', parent_id: parentId ?? null });
      }
      const source: V1Source = values.source ?? 'space';
      const strategy: V1IndexStrategy = values.wiki_enabled
        ? (values.rag_enabled ? 'rag_wiki' : 'wiki')
        : 'rag';
      const processing_configuration = finalizeProcessingConfiguration(
        values.processing_configuration ?? {}, source, strategy, values.qa_enabled ?? false,
      );
      return editing
        ? patchKnowledgeBaseV1(editing.id, { ...fields, processing_configuration })
        : createKnowledgeBaseV1({
            ...fields, type: 'document', parent_id: parentId ?? null,
            source, index_strategy: strategy, processing_configuration,
          });
    };

    payload()
      .then((saved) => {
        const switching = saved.qa_rebuild?.status === 'pending' || saved.qa_rebuild?.status === 'running';
        messageApi.success(switching ? t('knowledgeBase.qaLibrary.switchQueued')
          : editing ? t('common.saveSuccess') : t('common.createSuccess'));
        handleClose();
        if (!editing && values.content_type === 'qa') {
          navigate(`/knowledge-base/${saved.id}/private`);
        } else {
          refreshTable?.();
        }
      })
      .catch(() => undefined)
      .finally(() => setLoading(false));
  };

  const handleSubmit = () => {
    form
      .validateFields()
      .then((values) => {
        // Rebuild graph: ask for confirmation before submitting.
        const graphEnabled = Boolean(values.processing_configuration?.graph?.enabled);
        if (isRebuildMode && graphEnabled) {
          modal.confirm({
            title: t('knowledgeBase.rebuildConfirmTitle'),
            content: t('knowledgeBase.rebuildConfirmContent'),
            onOk: () => performSave(values),
            onCancel: () => {},
          });
          return;
        }
        performSave(values);
      })
      .catch(({ errorFields }) => {
        const first = errorFields?.[0];
        if (!first?.name?.length) return;
        const section = getFieldSection(first.name as (string | number)[]);
        if (section && section !== activeSection) {
          flushSync(() => setActiveSection(section));
        }
        form.scrollToField(first.name, { behavior: 'smooth', block: 'center', focus: true });
      });
  };

  /** When the chunking method changes in edit mode: restore the detail's chunking fields if the selected method matches the detail's, otherwise reset to the configuration-options defaults. */
  const handleChunkMethodChange = (method: string) => {
    if (!editing) return;
    const detailChunking = editing.processing_configuration?.defaults?.chunking;
    const detailMethod = detailChunking?.method ?? 'default';
    const source = method === detailMethod
      ? detailChunking
      : configurationOptions?.knowledge_defaults?.defaults?.chunking;
    form.setFieldValue(
      ['processing_configuration', 'defaults', 'chunking'],
      resolveChunking(method as V1ChunkingConfig['method'], source),
    );
  };

  /** Switch embedding model: confirm when editing an existing KB, revert to the original value on cancel. */
  const handleEmbeddingChange = (value?: string) => {
    if (!editing?.id || qa) {
      form.setFieldValue('embedding_id', value ?? null);
      return;
    }
    const previousValue = editing.embedding_id;
    if (!value || value === previousValue) {
      form.setFieldValue('embedding_id', value ?? null);
      return;
    }
    modal.confirm({
      title: t('common.updateWarning'),
      content: t('knowledgeBase.updateEmbeddingContent'),
      onOk: () => {
        form.setFieldValue('embedding_id', value);
      },
      onCancel: () => {
        form.setFieldValue('embedding_id', previousValue ?? null);
      },
    });
  };

  useImperativeHandle(ref, () => ({ handleOpen }));

  const isEditing = Boolean(editing?.id);
  const savingQa = qa && loading;
  const embeddingLocked = Boolean(qaTask?.task_id)
    || editing?.qa_rebuild?.status === 'pending'
    || editing?.qa_rebuild?.status === 'running';

  return (
    <RbModal
      className="kb-configuration-modal"
      title={isEditing ? t('knowledgeBase.editKnowledgeBase') : t('knowledgeBase.createModal.createTitle')}
      open={visible}
      onCancel={requestClose}
      closable={!savingQa}
      keyboard={!savingQa}
      width={860}
      destroyOnHidden
      footer={[
        qa && dirty && <span key="dirty" className="rb:float-left rb:leading-8 rb:text-gray-500 rb:text-xs">{t('knowledgeBase.qaLibrary.unsaved')}</span>,
        <Button key="cancel" disabled={savingQa} onClick={requestClose}>
          {t('common.cancel')}
        </Button>,
        <Button key="submit" type="primary" disabled={!customModels} loading={loading} onClick={handleSubmit}>
          {isEditing ? t('common.save') : t('knowledgeBase.createModal.createButton')}
        </Button>,
      ]}
    >
      <Form
        form={form}
        disabled={savingQa}
        onValuesChange={() => setDirty(settingsKey() !== initialSettings.current)}
        labelAlign="left"
        labelCol={{span: 12}}
        labelWrap={true}
        className="rb:grid rb:grid-cols-[200px_minmax(0,1fr)] rb:max-sm:grid-cols-[100px_minmax(0,1fr)] rb:h-[calc(100vh-202px)] rb:min-h-65 rb:overflow-hidden"
        initialValues={{
          content_type: 'document',
          qa_config: defaultQaConfig,
          source: 'space',
          rag_enabled: true,
          wiki_enabled: false,
          qa_enabled: false,
        }}
      >
        <Flex vertical gap={4} className="rb:h-full rb:overflow-y-auto rb-border-r rb:pr-3! rb:pt-1! rb:pb-3!" aria-label={t('knowledgeBase.createModal.configCategories')}>
          {sections.map((section) => (
            <div
              key={section.key}
              className={clsx(
                'rb:cursor-pointer rb:rounded-lg rb:font-medium rb:py-2.25 rb:px-3 rb:leading-5.5', {
                  'rb:bg-[#F2F4F7] rb:text-primary-600': activeSection === section.key,
                  'rb:hover:bg-[#F7F9FC]': activeSection !== section.key
                },
              )}
              aria-current={activeSection === section.key ? 'page' : undefined}
              onClick={() => setActiveSection(section.key)}
            >
              {t(section.label)}
            </div>
          ))}
        </Flex>

        <div className={clsx('rb:min-w-0 rb:overflow-auto rb:pl-4 rb:pr-2 rb:pb-6')}>
          {!customModels || !contentReady ? <OptionsLoading failed={failed} retry={retry} /> : (<>
            <BasicSection active={activeSection === 'basic'} editing={isEditing} />
            <ModelsSection active={activeSection === 'models'} customModels={customModels}
              editing={isEditing} qa={qa} onEmbeddingChange={handleEmbeddingChange}
              embeddingLocked={embeddingLocked} />
            {qa ? <QaSection active={activeSection === 'qa'} /> : <>
            <ParsingSection active={activeSection === 'parsing'} />
            <ChunkSection active={activeSection === 'chunk'} isParentChildMode={isParentChildMode} onChunkMethodChange={handleChunkMethodChange} />
            <MultimodalSection active={activeSection === 'multimodal'} customModels={customModels} />
            <AdvancedSection
              active={activeSection === 'advanced'}
              generatingEntityTypes={generatingEntityTypes}
              showEntityGenerate={showEntityGenerate}
              setShowEntityGenerate={setShowEntityGenerate}
              generateEntityTypes={generateEntityTypes}
            />
            </>}
          </>)}
        </div>
      </Form>
    </RbModal>
  );
});

export default CreateKnowledgeBaseModal;
export type { CreateKnowledgeBaseModalProps, CreateKnowledgeBaseModalRef } from './types';

