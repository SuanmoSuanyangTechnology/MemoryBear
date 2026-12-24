/**
 * Application Modal
 * Modal for creating and editing applications
 * Supports three application types: agent, multi_agent, and workflow
 */

import { useContext, forwardRef, useImperativeHandle, useState } from 'react';
import { Form, Input, Select } from 'antd';
import { useTranslation } from 'react-i18next';

import RadioGroupCard from '@/components/RadioGroupCard'
import type { ApplicationModalData, ApplicationModalRef, Application } from '../types'
import RbModal from '@/components/RbModal'
import { ConfigVersionContext } from '@/views/ApplicationConfig/hooks/useConfigVersion'
import { addApplication, updateApplication } from '@/api/application'
import { stringRegExp } from '@/utils/validator';
import { getMemoryConfigList } from '@/api/memory'
import type { Memory } from '@/views/MemoryManagement/types'
import ActiveMemoryConfig from '@/components/ActiveMemoryConfig'
import CustomSelect from '@/components/CustomSelect';
import { types } from '../constants'
import { ONTOLOGY_LIST } from '@redbear/memory-brick';
import PrivateWrap from '@/components/PrivateWrap';
import { typeIcons } from '../constants';
import { useUser } from '@/store/user';

const FormItem = Form.Item;

/**
 * Component props
 */
interface ApplicationModalProps {
  /** Callback to refresh application list */
  refresh: () => void;
}

/**
 * Modal for creating and editing applications
 */
const ApplicationModal = forwardRef<ApplicationModalRef, ApplicationModalProps>(({
  refresh
}, ref) => {
  const { t } = useTranslation();
  const { storageType } = useUser();
  const isNeo4j = storageType === 'neo4j';
  const [visible, setVisible] = useState(false);
  const [form] = Form.useForm<ApplicationModalData>();
  const [loading, setLoading] = useState(false)
  const [editVo, setEditVo] = useState<Application | null>(null)
  const showOntology = isNeo4j && Boolean(ONTOLOGY_LIST)

  const version = useContext(ConfigVersionContext)

  /** Close modal and reset form */
  const handleClose = () => {
    setVisible(false);
    form.resetFields();
    setLoading(false)
    setEditVo(null)
  };

  /** Open modal with optional application data for editing */
  const handleOpen = (application?: Application) => {
    if (
    
    
    
    ) {
      getActiveMemoryConfig()
    } else {
      setActiveMemoryConfig(null)
    }
    if (application) {
      setEditVo(application || null)
      form.setFieldsValue({
        name: application.name,
        type: application.type,
        description: application.description,
        tags: application.tags || [],
      })
    } else {
      form.resetFields();
    }
    setVisible(true);
  };
  /** Save application (create or update) */
  const handleSave = async () => {
    if (loading) return
    setLoading(true)
    try {
      const values = await form.validateFields()
      if (editVo) {
        if (!version) throw new Error('Missing application configuration provider')
        version.check(editVo)
        await version.save(config_version => updateApplication(editVo.id, {
          ...editVo, ...values, config_version,
        }))
      } else {
        await addApplication(values)
        refresh()
      }
      handleClose()
    } catch {
      // Keep input visible on validation, network and version errors.
    } finally {
      setLoading(false)
    }
  }
  const [activeMemoryConfig, setActiveMemoryConfig] = useState<Memory | null>(null)
  const getActiveMemoryConfig = () => {
    getMemoryConfigList()
      .then((res) => {
        setActiveMemoryConfig((res as Memory[]).find(item => item.is_active) || null)
      })
      .catch(() => {
        setActiveMemoryConfig(null)
      })
  }

  /** Expose methods to parent component */
  useImperativeHandle(ref, () => ({
    handleOpen,
    handleClose
  }));

  return (
    <RbModal
      title={t(`application.${editVo?.id ? 'editApplication' : 'createApplication'}`)}
      open={visible}
      onCancel={handleClose}
      okText={t('common.save')}
      onOk={handleSave}
      confirmLoading={loading}
    >
      <Form
        form={form}
        disabled={loading}
        layout="vertical"
        initialValues={{
          ontology_id: null
        }}
      >
        <FormItem
          name="name"
          label={t('application.applicationName')}
          rules={[
            { required: true, message: t('common.pleaseEnter') },
            { max: 50 },
            { pattern: stringRegExp, message: t('common.nameInvalid') },
          ]}
        >
          <Input placeholder={t('common.enter')} />
        </FormItem>
        <FormItem
          name="description"
          label={t('application.description')}
          rules={[{ max: 500 }]}
        >
          <Input.TextArea placeholder={t('common.enter')} />
        </FormItem>
        <FormItem
          name="tags"
          label={t('application.tags')}
        >
          <Select mode="tags" placeholder={t('common.pleaseEnter')} />
        </FormItem>
        
        <FormItem
          name="type"
          label={t('application.applicationType')}
          rules={[{ required: true, message: t('common.pleaseSelect') }]}
        >
          <RadioGroupCard
            options={types.map((type) => ({
              value: type,
              label: t(`application.${type}`),
              labelDesc: t(`application.${type}Desc`),
              icon: typeIcons[type],
            }))}
            disabled={!!editVo?.id}
            block={true}
          />
        </FormItem>

        {showOntology &&
          <PrivateWrap>
            {() => (
              <FormItem
                name="ontology_id"
                label={<>{t('application.ontology_id')} <span className="rb:text-gray-600 rb:text-[12px] rb:font-normal rb:ml-1">({t('application.ontologySubTitle')})</span></>}
                extra={t('application.ontologyExtra')}
              >
                <CustomSelect
                  url={ONTOLOGY_LIST}
                  placeholder={t('common.pleaseSelect')}
                  allTitle={t('application.ontologyUnassociated')}
                  format={(options) => {
                    return options.map(item => ({
                      value: item.ontology_id,
                      label: <div> {item.ontology_name} ({item.scene_name || '系统默认场景'} · {t('application.ontologyEmotionCount', { count: item.emotion_count })}) </div>
                    }))
                  }}
                />
              </FormItem>
            )}
          </PrivateWrap>
        }

        {isNeo4j &&
          <>
            <div className="rb:font-medium">{t('application.memoryConfiguration')}</div>
            <div className="rb:text-[12px] rb:text-gray-600">{t('application.memoryConfigurationDesc')}</div>

            <ActiveMemoryConfig
              activeMemoryConfig={activeMemoryConfig}
              variant="filled"
            />
          </>
        }
      </Form>
    </RbModal>
  );
});

export default ApplicationModal;