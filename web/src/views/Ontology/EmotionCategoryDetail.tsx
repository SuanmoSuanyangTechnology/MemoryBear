import { useEffect, useState } from 'react'
import { Button, Drawer, Flex, Spin, Typography } from 'antd'
import { useTranslation } from 'react-i18next'
import { getEmotionDetail, type EmotionDetail, type EmotionLabel, type EmotionStrategy } from './emotions'

interface Props {
  emotion?: EmotionLabel
  strategy?: EmotionStrategy
  onClose: () => void
  onViewStrategy: (code: string) => void
}

export default function EmotionCategoryDetail({ emotion, strategy, onClose, onViewStrategy }: Props) {
  const { i18n } = useTranslation()
  const en = i18n.resolvedLanguage?.startsWith('en')
  const [detail, setDetail] = useState<EmotionDetail>()
  const [failed, setFailed] = useState(false)
  const code = emotion?.emotion_code

  useEffect(() => {
    if (!code) return
    let current = true
    setFailed(false)
    setDetail(undefined)
    getEmotionDetail(code).then(
      (value) => { if (current) setDetail(value) },
      () => { if (current) setFailed(true) },
    )
    return () => { current = false }
  }, [code])

  const parent = detail?.parent_emotion_code

  return (
    <Drawer title={emotion?.emotion_label} open={!!emotion} onClose={onClose}>
      {failed && <Typography.Text type="danger">{en ? 'Unable to load emotion details' : '无法加载情绪详情'}</Typography.Text>}
      {!failed && !detail && <Spin />}
      {detail && parent && (
        <Flex vertical gap={16}>
          <div>
            <Typography.Text strong>{en ? 'Decision criteria' : '判定准则'}</Typography.Text>
            <Typography.Paragraph>{detail.decision_criteria}</Typography.Paragraph>
          </div>
          <div>
            <Typography.Text strong>{en ? 'Exclusion boundary' : '排除边界'}</Typography.Text>
            <Typography.Paragraph>{detail.exclusion_boundary}</Typography.Paragraph>
          </div>
          <Button onClick={() => onViewStrategy(parent)}>
            {en ? 'View reply strategy' : '查看策略'}
          </Button>
        </Flex>
      )}
      {detail && !detail.parent_emotion_code && (
        <Flex vertical gap={12}>
          <Typography.Text strong>{en ? 'Reply tone' : '回应基调'}</Typography.Text>
          <Typography.Paragraph>{strategy ? strategy.tone : detail.default_tone}</Typography.Paragraph>
          <Typography.Text strong>{en ? 'Do' : '应做'}</Typography.Text>
          <ul>{(strategy?.do_list ?? detail.default_do_list).map((item, i) => <li key={i}>{item}</li>)}</ul>
          <Typography.Text strong>{en ? 'Avoid' : '避免做'}</Typography.Text>
          <ul>{(strategy?.avoid_list ?? detail.default_avoid_list).map((item, i) => <li key={i}>{item}</li>)}</ul>
        </Flex>
      )}
    </Drawer>
  )
}
