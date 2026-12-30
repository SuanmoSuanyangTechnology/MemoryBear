import { type FC, useEffect, useState, useMemo, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import { useParams } from 'react-router-dom'
import ReactEcharts from 'echarts-for-react'
import { Progress, Row, Col, Flex} from 'antd'
import { DownOutlined } from '@ant-design/icons'

import Empty from '@/components/Empty'
import RbCard from '@/components/RbCard/Card'
import { getEmotionTags } from '@/api/memory'

/**
 * Word cloud data structure
 * @property {Array} tags - Emotion tags with statistics
 * @property {number} total_count - Total count of tags
 */
interface EmotionTagItem {
  emotion_type: string;
  display_name: string;
  count: number;
  percentage: number;
}

interface WordCloud {
  tags: Array<EmotionTagItem & { children?: EmotionTagItem[] }>;
  total_count: number;
  time_range?: string | null;
}

/** Wrap long radar indicator labels into multiple lines so they stay inside the canvas. */
const wrapRadarLabel = (label: string, maxChars = 6): string => {
  const normalized = (label || '').trim()
  if (!normalized || Array.from(normalized).length <= maxChars) return normalized
  const words = normalized.split(/\s+/)
  const tokens: string[] = []
  words.forEach((word) => {
    const chars = Array.from(word)
    if (chars.length <= maxChars) {
      tokens.push(word)
    } else {
      for (let i = 0; i < chars.length; i += maxChars) {
        tokens.push(chars.slice(i, i + maxChars).join(''))
      }
    }
  })

  const lines: string[] = []
  let current = ''
  tokens.forEach((token) => {
    const next = current ? `${current} ${token}` : token
    if (Array.from(next).length <= maxChars) {
      current = next
    } else {
      if (current) lines.push(current)
      current = token
    }
  })
  if (current) lines.push(current)
  return lines.join('\n')
}

/**
 * WordCloud Component
 * Displays emotion distribution as radar chart with statistics
 * Shows emotion types, counts, percentages, and average intensity
 */
const WordCloudCard: FC = () => {
  const { t } = useTranslation()
  const { id } = useParams()
  const chartRef = useRef<ReactEcharts>(null);
  const resizeScheduledRef = useRef(false)
  const [wordCloud, setWordCloud] = useState<WordCloud | null>(null)
  const [expandedTypes, setExpandedTypes] = useState<string[]>([])
  const [chartSize, setChartSize] = useState({ width: 0, height: 0 })

  useEffect(() => {
    getWordCloudData()
  }, [id])

  useEffect(() => {
    const chartInstance = chartRef.current?.getEchartsInstance()
    if (!chartInstance) return
    // Measure the ECharts root element itself; its parent Col includes grid gutter padding and is wider than the canvas.
    const chartElement = chartInstance.getDom()
    if (!chartElement) return

    const updateSize = () => {
      const rect = chartElement.getBoundingClientRect()
      const width = Math.round(rect.width)
      const height = Math.round(rect.height)
      setChartSize(prev => (prev.width === width && prev.height === height ? prev : { width, height }))
    }

    const handleResize = () => {
      if (resizeScheduledRef.current) return
      resizeScheduledRef.current = true
      requestAnimationFrame(() => {
        chartInstance?.resize()
        updateSize()
        resizeScheduledRef.current = false
      })
    }

    updateSize()
    const resizeObserver = new ResizeObserver(handleResize)
    resizeObserver.observe(chartElement)

    return () => {
      resizeObserver.disconnect()
    }
  }, [wordCloud])

  const getWordCloudData = () => {
    if (!id) {
      return
    }
    getEmotionTags(id)
      .then((res) => {
        setWordCloud(res as WordCloud)
      })
  }
  const radarOption = useMemo(() => {
    if (!wordCloud?.tags.length) return {}
    
    const radarData = wordCloud.tags.map(item => ({
      name: item.display_name,
      value: item.percentage,
      count: item.count,
      percentage: item.percentage
    }))

    // Dynamic outer-ring max: highest percentage + ~10% headroom,
    // rounded up to a multiple of 10, capped at 100.
    // e.g. 24.8% -> 30, 50% -> 60, 95% -> 100.
    const maxPercentage = Math.max(...radarData.map(item => item.percentage))
    const outerMax = Math.min(Math.ceil((maxPercentage * 1.1) / 10) * 10, 100)
    const customValues = [1, 2, 3, 4, 5].map((step) => Math.round((outerMax / 5) * step))

    // Adapt label wrapping and radar radius to the actual chart size so labels
    // on the left/right (and top/bottom) are never clipped on small screens.
    const chartWidth = chartSize.width || 300
    const chartHeight = chartSize.height || 320
    const compact = chartWidth < 320
    const fontSize = compact ? 10 : 12
    const lineHeight = compact ? 13 : 15
    const maxChars = chartWidth < 230 ? 4 : chartWidth < 320 ? 5 : 6
    const axisNameGap = compact ? 12 : 16
    const labelWidth = maxChars * fontSize + 4
    const padding = 8
    const wrappedLabels = radarData.map(item => wrapRadarLabel(item.name, maxChars))
    const maxLines = Math.max(...wrappedLabels.map(label => label.split('\n').length), 1)
    const centerYRatio = 0.52
    const centerY = chartHeight * centerYRatio
    const maxRadiusByWidth = chartWidth / 2 - labelWidth - axisNameGap - padding
    const maxRadiusByHeight = Math.min(
      centerY - maxLines * lineHeight - axisNameGap - padding,
      chartHeight - centerY - maxLines * lineHeight - axisNameGap - padding,
    )
    const radarRadius = Math.max(16, Math.floor(Math.min(maxRadiusByWidth, maxRadiusByHeight, 180)))

    return {
      color: ['#155EEF'],
      radar: {
        // Use a computed pixel radius so indicator labels stay inside the canvas on narrow screens.
        radius: radarRadius,
        center: ['50%', '52%'],
        axisNameGap,
        axisName: {
          color: '#5B6167',
          fontSize,
          lineHeight,
          width: labelWidth,
          overflow: 'break',
          formatter: (value: string) => wrapRadarLabel(value, maxChars),
        },
        indicator: radarData.map(item => ({
          name: item.name,
          max: outerMax,
          min: 1,
          color: '#5B6167',
          axisLine: {
            lineStyle: {
              color: '#EBEBEB'
            }
          },
          splitLine: {
            show: false,
          },
          axisLabel: {
            show: true,
            color: '#A8A9AA',
            fontSize: 10,
            customValues,
            align: 'center',
            margin: 0,
          }
        }))
      },
      series: [{
        type: 'radar',
        name: 'Emotion Intensity',
        data: [{
          value: radarData.map(item => item.value),
          name: 'Emotion Intensity',
          symbol: 'circle'
        }]
      }]
    }
  }, [wordCloud, chartSize, t])

  return (
    <RbCard
      title={t('statementDetail.wordCloud')}
      headerType="borderless"
      headerClassName="rb:min-h-[50px]! rb:font-[MiSans-Bold] rb:font-bold"
      bodyClassName='rb:px-[22px]! rb:pb-[28px]! rb:pt-0! rb:h-[calc(100%-54px)]! rb:overflow-hidden!'
      className="rb:h-full!"
    >
      {wordCloud?.total_count && wordCloud?.total_count > 0
        ? <Row gutter={58} className="rb:h-full! rb:overflow-hidden!">
          <Col span={12} className="rb:h-full! rb:overflow-hidden!">
            <ReactEcharts
              ref={chartRef}
              option={radarOption}
              style={{ width: '100%', height: 'calc(100% - 88px)', minHeight: '320px' }}
            />
            <div className="rb:text-center rb:bg-gray-100 rb:rounded-lg rb:p-2.5 rb:mt-4">
              <span className="rb:font-[MiSans-Heavy] rb:font-bold rb:text-[24px] rb:leading-8">{wordCloud.total_count}</span><br />
              <span className="rb:text-gray-600 rb:leading-5">{t('statementDetail.totalCount')}</span>
            </div>
          </Col>
          <Col span={12} className="rb:h-full! rb:overflow-hidden!">
            <Flex vertical gap={8} className="rb:pt-1! rb:h-full! rb:max-h-101.25! rb:overflow-y-auto!">
              {wordCloud.tags.map(item => {
                const hasChildren = Boolean(item.children && item.children.length > 0)
                const expanded = expandedTypes.includes(item.emotion_type)
                return (
                  <div key={item.emotion_type}>
                    <Flex
                      align="center"
                      justify="space-between"
                      className={hasChildren ? 'rb:cursor-pointer' : undefined}
                      onClick={() => {
                        if (!hasChildren) return
                        setExpandedTypes(prev =>
                          prev.includes(item.emotion_type)
                            ? prev.filter(type => type !== item.emotion_type)
                            : [...prev, item.emotion_type]
                        )
                      }}
                    >
                      <div>
                        <span className="rb:font-medium rb:text-gray-800">{item.display_name}</span>
                        <span className="rb:font-regular rb:text-gray-600">({item.count} {t('statementDetail.pieces')})</span>
                      </div>
                      <Flex align="center" gap={4}>
                        <div className="rb:font-medium">{item.percentage.toFixed(1)}%</div>
                        {hasChildren && (
                          <DownOutlined
                            className={`rb:text-gray-400 rb:text-[10px] rb:transition-transform ${expanded ? '' : 'rb:-rotate-90'}`}
                          />
                        )}
                      </Flex>
                    </Flex>
                    <Progress strokeColor="#155EEF" percent={item.percentage} showInfo={false} />
                    {expanded && hasChildren && (
                      <Flex vertical gap={4} className="rb:pl-5 rb:pt-2 rb:mt-1 rb:rounded-md rb:bg-[#FAFBFD] rb:px-2.5! rb:py-2!">
                        {(item.children ?? []).map(child => (
                          <div key={child.emotion_type}>
                            <Flex align="center" justify="space-between" className="rb:text-[11px]">
                              <div>
                                <span className="rb:font-regular rb:text-gray-600">{child.display_name}</span>
                              </div>
                              <div className="rb:font-regular rb:text-gray-600">{child.count} {t('statementDetail.pieces')} · {child.percentage.toFixed(1)}%</div>
                            </Flex>
                            <Progress strokeColor="#155EEF" percent={child.percentage} showInfo={false} strokeWidth={3} className="" />
                          </div>
                        ))}
                      </Flex>
                    )}
                  </div>
                )
              })}
            </Flex>
          </Col>
        </Row>
        : <Empty size={88} />
      }
    </RbCard>
  )
}

export default WordCloudCard