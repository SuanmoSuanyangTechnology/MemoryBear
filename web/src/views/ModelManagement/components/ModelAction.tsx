/**
 * Add/remove/locked action button shared by grid cards and list rows.
 */

import clsx from 'clsx';
import { Flex, Tooltip } from 'antd';
import { CheckOutlined, CloseOutlined, LoadingOutlined, PlusOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import { plazaCls } from '../plazaStyles';
import type { PendingAction, PlazaModel } from '../plazaTypes';

interface ModelActionProps {
  model: PlazaModel;
  pending?: PendingAction | null;
  onAdd: (model: PlazaModel) => void;
  onRemove: (model: PlazaModel) => void;
  placement?: 'top' | 'left';
  /** Whether the user has `tenant.models:add_model` (add / cancel-add plaza models). */
  canManage?: boolean;
}

const ModelAction = ({
  model,
  pending,
  onAdd,
  onRemove,
  placement = 'top',
  canManage = true,
}: ModelActionProps) => {
  const { t } = useTranslation();
  const locked = model.is_official && model.is_added;
  const label = locked
    ? t('modelNew.officialLockedHint')
    : model.is_added
      ? t('modelNew.cancelAdd')
      : t('common.add');

  if (locked) {
    return (
      <Tooltip title={label} placement={placement}>
        <span aria-label={label} className={clsx(plazaCls.actionBtn, plazaCls.actionBtnLocked)}>
          <CheckOutlined />
        </span>
      </Tooltip>
    );
  }

  if (!canManage) {
    return null;
  }

  return (
    <Tooltip title={label} placement={placement}>
      <button
        type="button"
        aria-label={label}
        disabled={Boolean(pending)}
        onClick={(event) => {
          event.stopPropagation();
          if (pending) return;
          if (model.is_added) {
            onRemove(model);
          } else {
            onAdd(model);
          }
        }}
        className={clsx(
          plazaCls.actionBtn,
          plazaCls.actionBtnButton,
          'rb:group',
          model.is_added
            ? [plazaCls.actionBtnAdded, plazaCls.actionBtnHoverAdded]
            : [plazaCls.actionBtnDefault, plazaCls.actionBtnHoverDark],
        )}
      >
        {pending ? (
          <LoadingOutlined spin />
        ) : model.is_added ? (
          <>
            <Flex component="span" align="center" justify="center" className="rb:group-hover:hidden!">
              <CheckOutlined />
            </Flex>
            <Flex component="span" align="center" justify="center" className="rb:hidden! rb:group-hover:inline-flex!">
              <CloseOutlined />
            </Flex>
          </>
        ) : (
          <PlusOutlined />
        )}
      </button>
    </Tooltip>
  );
};

export default ModelAction;
