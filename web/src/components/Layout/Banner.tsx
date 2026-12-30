import { useEffect, useState, type FC } from 'react';
import { Alert, App, Button, Flex } from 'antd';
import { ExclamationCircleFilled, LeftOutlined, RightOutlined } from '@ant-design/icons';
import Marquee from 'react-fast-marquee';
import { useTranslation } from 'react-i18next';

import {
  buildNotificationScopeKey,
  useNotification,
} from '@/store/notification';
import { useUser } from '@/store/user';
import { isPrivateAvailable } from '@/utils/private';
import { formatDateTime } from '@/utils/format';
import RbMarkdown from '@/components/Markdown';
import RbModal from '@/components/RbModal';
import styles from './Banner.module.css';

const BannersInner: FC<{ className?: string }> = ({ className }) => {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const user = useUser((state) => state.user);

  const {
    bannerMessages,
    modalMessages,
    closeBanner,
    dismissModals,
    markModalsRead,
    setScope,
    acquireRealtimeHost,
    releaseRealtimeHost,
  } = useNotification();

  const [currentIndex, setCurrentIndex] = useState(0);
  const [submittingRead, setSubmittingRead] = useState(false);

  const scopeKey = buildNotificationScopeKey(user as Record<string, unknown>);

  // Keep realtime alive across brief layout transitions (e.g. AuthLayout <-> AuthSpaceLayout
  // or route-guard Spin flicker) while still tearing down when leaving authenticated layouts.
  useEffect(() => {
    acquireRealtimeHost();
    return () => {
      releaseRealtimeHost();
    };
  }, [acquireRealtimeHost, releaseRealtimeHost]);

  // Bind realtime lifecycle & cross-tab scope to current tenant + account
  useEffect(() => {
    setScope(scopeKey);
  }, [scopeKey, setScope]);

  // Clamp modal page index whenever the pending modal queue shrinks or resets
  useEffect(() => {
    if (modalMessages.length === 0) {
      setCurrentIndex(0);
      return;
    }
    setCurrentIndex((prev) => Math.min(prev, modalMessages.length - 1));
  }, [modalMessages]);

  const activeModal = modalMessages[currentIndex] ?? modalMessages[0] ?? null;
  const isMulti = modalMessages.length > 1;

  // Closing via X, "关闭" button, or Esc hides this batch for the same (id, version)
  // without marking unread announcements as read (PRD §12.3 / §12.4 + Prototype AC59/AC62).
  const handleCloseModal = () => {
    if (submittingRead || modalMessages.length === 0) return;
    dismissModals(modalMessages.map((item) => ({ id: item.id, version: item.version })));
  };

  // Single modal -> "标为已读"; Multi modal -> "一键已读（N）"
  const handleMarkModalRead = async () => {
    if (submittingRead || modalMessages.length === 0) return;
    const targets = isMulti
      ? modalMessages.map((item) => ({ id: item.id, version: item.version }))
      : activeModal
        ? [{ id: activeModal.id, version: activeModal.version }]
        : [];
    if (targets.length === 0) return;

    setSubmittingRead(true);
    try {
      const result = await markModalsRead(targets);
      if (result.marked > 0) {
        message.success(
          t('notificationCenter.messages.markedModalsReadCount', { count: result.marked }),
        );
      }
      if (result.failed > 0) {
        message.error(t('notificationCenter.messages.markReadFailed'));
      }
    } finally {
      setSubmittingRead(false);
    }
  };

  const renderAnnouncementModal = () => {
    if (!activeModal) return null;

    const modalTitle = (
      <Flex align="flex-start" gap={12} className={styles.title} aria-live="polite">
        <ExclamationCircleFilled className={styles.noticeIcon} aria-hidden="true" />
        <div className={styles.heading}>
          {activeModal.title}
          {activeModal.published_at && (
            <div className={styles.publishedAt}>
              {formatDateTime(activeModal.published_at, 'YYYY-MM-DD HH:mm')}
            </div>
          )}
        </div>
      </Flex>
    );

    const footer = (
      <Flex align="center" wrap gap={8}>
        {isMulti && (
          <Flex align="center" gap={4} className={styles.pager}>
            <Button
              type="text"
              aria-label={t('notificationCenter.actions.prevAnnouncement')}
              icon={<LeftOutlined />}
              disabled={currentIndex <= 0 || submittingRead}
              onClick={() => setCurrentIndex((prev) => Math.max(0, prev - 1))}
            />
            <span className={styles.counter} aria-live="polite">
              {currentIndex + 1} / {modalMessages.length}
            </span>
            <Button
              type="text"
              aria-label={t('notificationCenter.actions.nextAnnouncement')}
              icon={<RightOutlined />}
              disabled={currentIndex >= modalMessages.length - 1 || submittingRead}
              onClick={() => setCurrentIndex((prev) => Math.min(modalMessages.length - 1, prev + 1))}
            />
          </Flex>
        )}
        <Flex gap={8} className={styles.actions}>
          <Button disabled={submittingRead} onClick={handleCloseModal}>
            {t('notificationCenter.actions.close')}
          </Button>
          <Button
            type="primary"
            loading={submittingRead}
            onClick={() => void handleMarkModalRead()}
          >
            {isMulti
              ? t('notificationCenter.actions.markAllModalsRead', { count: modalMessages.length })
              : t('notificationCenter.actions.markRead')}
          </Button>
        </Flex>
      </Flex>
    );

    return (
      <RbModal
        open
        title={modalTitle}
        closable
        maskClosable={false}
        keyboard
        centered
        footer={footer}
        onCancel={handleCloseModal}
      >
        <div className={styles.content}>
          <RbMarkdown content={activeModal.content} skipHtml isNeedCopy={false} />
        </div>
      </RbModal>
    );
  };

  /* ------------------------------- Top Banner ------------------------------- */

  const firstBanner = bannerMessages[0];

  return (
    <>
      {firstBanner && (
        <Alert
          key={firstBanner.id}
          type={!firstBanner.theme || firstBanner.theme === 'orange' ? 'warning' : 'error'}
          banner
          message={
            <Marquee pauseOnHover gradient={false}>
              {firstBanner.title}
              {firstBanner.summary ? ` ${firstBanner.summary}` : ''}
            </Marquee>
          }
          closable
          onClose={() => {
            void closeBanner(firstBanner.id);
          }}
          className={className || 'rb:mb-3!'}
        />
      )}
      {renderAnnouncementModal()}
    </>
  );
};

const Banners: FC<{ className?: string }> = (props) => {
  if (!isPrivateAvailable) return null;
  return <BannersInner {...props} />;
};

export default Banners;
