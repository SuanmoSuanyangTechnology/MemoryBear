import { type FC, useRef, useEffect, useState } from 'react'
import clsx from 'clsx'
import { Spin, Flex, Button, Pagination, Tooltip, App } from 'antd'
import { SoundOutlined, WarningOutlined } from '@ant-design/icons'
import { useTranslation } from 'react-i18next'
import copy from 'copy-to-clipboard'

import Markdown from '@/components/Markdown'
import type { ChatContentProps, ChatItem, CitationItem } from './types'
import MessageFiles from './MessageFiles'
import MoreDropdown from '@/components/MoreDropdown'
import InterventionList from './InterventionList'
import MemoryRecall from './MemoryRecall'
import WaitingModelResponse from './WaitingModelResponse'
import LogDetailTimeline from '@/views/ApplicationConfig/components/LogDetailTimeline'
import {
  buildTimelineSteps,
  hydrateTimelineSteps,
  isMemoryStageStep,
  sortTimelineSteps,
  type Timeline,
  type TimelineChatItem,
} from '@/views/ApplicationConfig/utils/logTimeline'

const getFileUrl = (file: any) => {
  return file.thumbUrl || file.url || (file.originFileObj ? URL.createObjectURL(file.originFileObj) : undefined)
}

/**
 * Chat Content Display Component
 * Responsible for rendering chat message list, supports different role message styles and auto-scrolling
 */
const ChatContent: FC<ChatContentProps> = ({
  classNames,
  contentClassNames,
  data = [],
  streamLoading = false,
  showMemoryRecall = true,
  memoryRecallStreaming = false,
  empty,
  labelPosition = 'bottom',
  labelFormat,
  errorDesc,
  renderRuntime,
  source,
  onSend,
  userIcon,
  assistantIcon,
  isSupportTools = false,
  handleFeedback,
  isEnded = true,
  deleteMsg,
  reportMsg,
  regenerateMaxCount,
  regenerateMessages,
  handleVersionChange,
  handleInterventionActionClick,
  handleFavorite,
  isAlwaysShowAssistantTools = false,
  loadEarlierMessages,
  loadingEarlier = false,
}) => {
  const { t } = useTranslation()
  const { message: messageApi } = App.useApp()
  // Scroll container reference for controlling auto-scroll to bottom
  const scrollContainerRef = useRef<(HTMLDivElement | null)>(null)
  const prevDataLengthRef = useRef(data.length);
  const isScrolledToBottomRef = useRef(true);
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const [expandedReasoning, setExpandedReasoning] = useState<Set<number>>(new Set())
  const [manualToggledReasoning, setManualToggledReasoning] = useState<Set<number>>(new Set())
  const [expandedInterventions, setExpandedInterventions] = useState<Set<string>>(new Set())
  const [manualToggledInterventions, setManualToggledInterventions] = useState<Set<string>>(new Set())

  const toggleReasoning = (index: number) => {
    setManualToggledReasoning(prev => new Set(prev).add(index))
    setExpandedReasoning(prev => {
      const next = new Set(prev)
      if (next.has(index)) {
        next.delete(index)
      } else {
        next.add(index)
      }
      return next
    })
  }

  const toggleIntervention = (messageIndex: number, interventionIndex: number) => {
    const key = `${messageIndex}-${interventionIndex}`
    setManualToggledInterventions(prev => new Set(prev).add(key))
    setExpandedInterventions(prev => {
      const next = new Set(prev)
      if (next.has(key)) {
        next.delete(key)
      } else {
        next.add(key)
      }
      return next
    })
  }

  const isInterventionExpanded = (messageIndex: number, interventionIndex: number, resolved_action_id?: string) => {
    const key = `${messageIndex}-${interventionIndex}`
    if (manualToggledInterventions.has(key)) return expandedInterventions.has(key)
    // Collapse by default when resolved_action_id is present, otherwise expand
    return !resolved_action_id
  }

  const isReasoningExpanded = (index: number) => {
    if (manualToggledReasoning.has(index)) return expandedReasoning.has(index)
    const item = Array.isArray(data[index]) ? (data[index] as ChatItem[]).find(item => item.is_current) : data[index]
    return !(item as ChatItem)?.content
  }
  const [playingIndex, setPlayingIndex] = useState<string | null>(null)

  const handlePlay = (audio_url?: string | null, audio_status?: string) => {
    if (!audio_url || (audio_status !== 'completed' && typeof audio_status === 'string')) return
    if (playingIndex === audio_url) {
      audioRef.current?.pause()
      setPlayingIndex(null)
      return
    }
    if (audioRef.current) {
      audioRef.current.pause()
    }
    const audio = new Audio(audio_url)
    audioRef.current = audio
    audio.play()
    setPlayingIndex(audio_url)
    audio.onended = () => setPlayingIndex(null)
  }
  
  // Track scroll position to determine if user is at bottom
  useEffect(() => {
    const handleScroll = () => {
      if (scrollContainerRef.current) {
        const { scrollTop, scrollHeight, clientHeight } = scrollContainerRef.current;
        // Consider user is at bottom if within 100px of the bottom
        isScrolledToBottomRef.current = scrollHeight - scrollTop - clientHeight < 100;
      }
    };
    
    const container = scrollContainerRef.current;
    if (container) {
      container.addEventListener('scroll', handleScroll);
      // Initial check
      handleScroll();
    }
    
    return () => {
      if (container) {
        container.removeEventListener('scroll', handleScroll);
      }
    };
  }, []);

  // Auto-scroll to bottom when data changes to show latest messages
  // When data array length remains unchanged, if data is updated and user manually scrolled up, don't auto-scroll to bottom
  // When data array length changes, auto-scroll to bottom
  // If already scrolled to bottom, will auto-scroll to bottom
  useEffect(() => {
    if (playingIndex && !data.some(vo => {
      const item: ChatItem | undefined = Array.isArray(vo) ? vo.find(item => item.is_current) : vo
      return item?.meta_data?.audio_url === playingIndex
    })) {
      audioRef.current?.pause()
      setPlayingIndex(null)
    }
    setTimeout(() => {
      if (scrollContainerRef.current) {
        // Auto-scroll if data length changed OR user is currently at bottom
        if (data.length !== prevDataLengthRef.current || isScrolledToBottomRef.current) {
          scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight;
          isScrolledToBottomRef.current = true;
        }
        prevDataLengthRef.current = data.length;
      }
    }, 0);
  }, [data, playingIndex])

  const handleDownload = (file: any) => {
    if (file.thumbUrl || file.originFileObj) {
      const url = getFileUrl(file)
      const link = document.createElement('a')
      link.href = url
      link.download = file.name
      document.body.appendChild(link)
      link.click()
      link.remove()
      if (!file.thumbUrl && !file.url && file.originFileObj) {
        setTimeout(() => URL.revokeObjectURL(url), 1000)
      }
      return
    }
    window.open(getFileUrl(file), '_blank')
  }
  const onFormSubmit = (values: Record<string, any>) => {
    onSend?.(JSON.stringify(values))
  }

  const escapeHtml = (text: string) => {
    return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#039;')
  }

  const getTimeline = (item: ChatItem): Timeline | undefined => {
    const streamed = (item as TimelineChatItem).timeline
    if (streamed?.steps?.length) {
      return { ...streamed, steps: sortTimelineSteps(streamed.steps) }
    }
    const persisted = item.meta_data?.timeline
    if (!persisted?.steps?.length) return undefined
    const hydrated = hydrateTimelineSteps(
      { ...persisted, steps: sortTimelineSteps(persisted.steps) },
      item.content,
      item.meta_data?.reasoning_content,
    )
    const unresolved = hydrated.steps.some(step =>
      (step.type === 'text' || step.type === 'reasoning')
      && step.content === undefined
      && Number(step.length || 0) > 0
    )
    if (unresolved) return undefined
    return buildTimelineSteps(hydrated, [])
  }

  const getTimelineText = (item: ChatItem) =>
    (getTimeline(item)?.steps || [])
      .filter(step => step.type === 'text')
      .map(step => step.content || '')
      .join('\n')

  const formatContent = (item: ChatItem) => {
    if (getTimeline(item)?.steps?.length) return getTimelineText(item)
    return renderRuntime && item.meta_data?.outputs && item.meta_data?.outputs?.length > 1
      ? item.meta_data?.outputs.map(vo => vo.content).join('\n')
      : renderRuntime && item.content && item.content.length > 0
      ? item.content
      : renderRuntime && item.meta_data?.error && item.meta_data?.error.length > 0 
      ? escapeHtml(item.meta_data?.error)
      : renderRuntime && item.subContent
      ? ''
      : item.meta_data?.error && item.meta_data?.error.length > 0 && item.content && item.content?.length > 0
      ? item.content
      : item.meta_data?.error && item.meta_data?.error.length > 0
      ? escapeHtml(item.meta_data?.error)
      : item.meta_data?.outputs && item.meta_data?.outputs?.length > 1
      ? item.meta_data?.outputs.map(vo => vo.content).join('\n')
      : item.content && item.content.length > 0
      ? item.content
        : errorDesc ?? ''
  }
  const moreDropdownItems = (item: ChatItem) => {
    const items = []
    if (deleteMsg) {
      items.push({
        key: 'delete',
        icon: <div className="rb:size-4 rb:bg-cover rb:cursor-pointer rb:bg-[url('@/assets/images/common/delete_red_big.svg')]" />,
        label: t('common.delete'),
        onClick: () => deleteMsg(item)
      })
    }
    if (reportMsg) {
      items.push({
        key: 'report',
        icon: <WarningOutlined />,
        label: t('memoryConversation.report'),
        onClick: () => reportMsg(item)
      })
    }
    return items
  }
  const handlePageChange = (page: number, vo: ChatItem[]) => {
    const nextItem = vo.find(v => v.version === page)
    if (!nextItem) return
    handleVersionChange?.(page, nextItem)
  }
  const onActionClick = (actionId: string, fieldValues: Record<string, string>, execution_id?: string, node_id?: string) => {
    handleInterventionActionClick?.(actionId, fieldValues, execution_id, node_id)
  }
  const handleRegenerateMessages = (item: ChatItem, isNotSupportRegenerate: boolean) => {
    if (isNotSupportRegenerate) {
      return
    }
    regenerateMessages?.(item)
  }
  const handleCopy = (item: ChatItem) => {
    copy(formatContent(item))
    messageApi.success(t('common.copySuccess'))
  }
  return (
    <div ref={scrollContainerRef} className={clsx("rb:relative rb:h-full! rb:min-h-0! rb:overflow-y-auto", classNames)}>
      {loadEarlierMessages && (
        <Flex justify="center" className="rb:py-4">
          <Button
            color="default" variant="filled"
            className="rb:h-6! rb:text-[12px]! rb:text-gray-600! rb:mb-3!" 
            onClick={loadEarlierMessages}
            loading={loadingEarlier}
            disabled={loadingEarlier}
          >
            {t('workingDetail.loadEarlier')}
          </Button>
        </Flex>
      )}
      {data.length === 0
        ? <div className="rb:h-full! rb:min-h-0! rb:overflow-y-auto">{empty}</div> // Display empty state, ensure it fills ChatContent height and stays scrollable on overflow
        : data.map((vo, index) => {
          const item: ChatItem | undefined = Array.isArray(vo) ? vo?.find(v => v.is_current) : vo;
          const isNotSupportRegenerate = typeof regenerateMaxCount === 'number' && regenerateMaxCount <= (Array.isArray(vo) ? vo.length : 1)
          const isActiveStream = memoryRecallStreaming && index === data.length - 1
          const memoryRetrieval = item?.meta_data?.memory_retrieval
          const hasMemoryRecall = Boolean(memoryRetrieval?.tool_calls?.length)
          if (!item) return null
          const outputs = item.meta_data?.outputs?.filter(output => output.content && output.content.trim() !== '')
          const timeline = getTimeline(item)
          const timelineSteps = timeline?.steps || []
          const hasTimeline = Boolean(timelineSteps.length)
          const timelineHasReasoning = timelineSteps.some(step => step.type === 'reasoning')
          // A long_term_memory step with memory_stage frames renders the recall
          // panel in place, so skip the standalone panel after the timeline.
          const memoryRecallInTimeline = hasTimeline && timelineSteps.some(step => isMemoryStageStep(step, memoryRetrieval))
          const shouldShowMemoryRecall = hasMemoryRecall && !memoryRecallInTimeline && (!isActiveStream || showMemoryRecall)
          const shouldShowStreamSpinner = isActiveStream && item?.content === '' && !renderRuntime && !shouldShowMemoryRecall && !hasTimeline
          return (
            <div key={index} className={clsx("rb:relative", {
              'rb:mt-6': index !== 0, // Add top margin for non-first messages
              'rb:right-0 rb:text-right': item.role === 'user', // User messages right-aligned
              'rb:left-0 rb:text-left': item.role === 'assistant', // Assistant messages left-aligned
            })}>
              {/* Show a loading state while streaming has no content to display yet */}
              {shouldShowStreamSpinner || (streamLoading && index === data.length - 1 && item.content === '' && !renderRuntime && !shouldShowMemoryRecall && !hasTimeline)
                ? <Spin />
                : <>
                  <Flex
                    justify={item.role === 'user' ? "end" : "start"}
                    gap={12}
                    className="rb:max-w-full! rb:overflow-hidden!"
                  >
                    {/* Assistant icon */}
                    {item.role === 'assistant' && assistantIcon}
                    <div
                      className={clsx("rb:min-w-0!", item.role === 'assistant' && assistantIcon ? "rb:flex-1" : "rb:w-full!")}
                    >
                      {/* Top label (such as timestamp, username, etc.) */}
                      {labelPosition === 'top' &&
                        <div className="rb:text-gray-600 rb:text-[12px] rb:leading-4 rb:font-regular rb:px-1">
                          {labelFormat(item)}
                        </div>
                      }
                      <MessageFiles files={item.meta_data?.files ?? []} contentClassNames={contentClassNames} onDownload={handleDownload} />
                      {/* Message bubble */}
                      <div className={clsx('rb:text-left rb:leading-5 rb:inline-block rb:wrap-break-word rb:relative', item.role === 'user' ? contentClassNames : '', {
                        // Error message style (content is null and not assistant message)
                        
                        // Assistant message style
                        'rb:bg-[#E3EBFD] rb:p-[10px_12px_2px_12px] rb:rounded-lg rb:max-w-130': item.role === 'user',
                        'rb:max-w-full rb:w-full': item.role === 'assistant',
                        // User message style
                        'rb:text-gray-800': item.role === 'assistant' && (item.content || item.content === '' || typeof renderRuntime === 'function'),
                        'rb:mt-1': labelPosition === 'top',
                        'rb:mb-1': labelPosition === 'bottom',
                        'rb:pl-7': item.role === 'assistant' && typeof item.meta_data?.error === 'string' && typeof renderRuntime !== 'function',
                      })}>
                        {hasTimeline
                          ? <LogDetailTimeline item={{ ...item, timeline } as TimelineChatItem} source={source || ''} isStreaming={isActiveStream} />
                          : item.subContent && renderRuntime && renderRuntime(item, index)}
                        {shouldShowMemoryRecall && memoryRetrieval && (
                          <MemoryRecall
                            retrieval={memoryRetrieval}
                            assistantContent={item.content}
                            isStreaming={isActiveStream}
                          />
                        )}
                        {item.meta_data?.reasoning_content && !timelineHasReasoning &&
                          <div className={clsx("rb:mb-4 rb-border rb:rounded-xl rb:px-4 rb:pt-4 rb:bg-white", {
                            'rb:hover:bg-gray-100 rb:w-64': !isReasoningExpanded(index)
                          })}>
                            <Flex
                              align="center"
                              justify="space-between"
                              className="rb:font-medium rb:pb-4!"
                            >
                              <span>{t('memoryConversation.reasoning_content')}</span>
                              <Flex
                                align="center"
                                justify="center"
                                className={clsx("rb:size-6.5 rb:cursor-pointer rb-border rb:rounded-lg", {
                                  'rb:hover:bg-gray-100!': isReasoningExpanded(index)
                                })}
                                onClick={() => toggleReasoning(index)}
                              >
                                <div
                                  className={clsx("rb:size-4 rb:bg-cover", {
                                    'rb:bg-[url("@/assets/images/conversation/compress.svg")]': isReasoningExpanded(index),
                                    'rb:bg-[url("@/assets/images/conversation/expand.svg")]': !isReasoningExpanded(index)
                                  })}
                                ></div>
                            </Flex>
                            </Flex>
                            {isReasoningExpanded(index) &&
                              <Markdown content={item.meta_data.reasoning_content} className="rb:text-gray-600 rb:text-[12px]" />
                            }
                          </div>
                        }
                        {((item.status && item.status !== 'completed') || typeof item.meta_data?.error === 'string') && typeof renderRuntime !== 'function' &&
                          <div className={clsx("rb:size-5 rb:bg-cover rb:bg-[url('@/assets/images/conversation/exclamation_circle.svg')] rb:absolute", {
                            'rb:-left-7!': item.status && item.status !== 'completed' && item.role === 'user',
                            'rb:left-0!': item.role === 'assistant' && typeof item.meta_data?.error === 'string',
                          })}></div>
                        }
                        {item.interventions && item.interventions.length > 0 && (
                          <InterventionList
                            interventions={item.interventions}
                            messageIndex={index}
                            isExpanded={isInterventionExpanded}
                            toggle={toggleIntervention}
                            onActionClick={onActionClick}
                            isEdit={typeof handleInterventionActionClick === 'function'}
                          />
                        )}
                        {/* Render message content using Markdown component */}
                        {/* Distinguish rendering for multi-answer responses */}
                        {!hasTimeline && (outputs && outputs?.length > 1
                          ? <Flex vertical gap={8} align="start" className="rb:max-w-full! rb:overflow-hidden!">
                            {outputs?.map((output, idx: number) => (
                              <div key={idx} className="rb:bg-gray-100 rb:rounded-xl rb:px-3 rb:pt-2.5 rb:pb-0.5 rb:overflow-hidden! rb:max-w-full!">
                                <div className="rb:text-gray-600 rb:text-[12px] rb:mb-3">{t('application.reply')} {idx + 1}</div>
                                <Markdown
                                  content={formatContent(output)}
                                  onFormSubmit={onFormSubmit}
                                  className={clsx({ 'rb:text-red-500': (item.status && !['completed', 'waiting_human', 'running'].includes(item.status as string)) || (errorDesc && item.role === 'assistant' && item.content === null && !renderRuntime) || (item.role === 'assistant' && typeof item.meta_data?.error === 'string'), })}
                                />
                              </div>
                            ))}
                          </Flex>
                          : <Markdown
                            content={formatContent(item)}
                            onFormSubmit={onFormSubmit}
                            className={clsx({ 'rb:text-red-500': (item.status && !['completed', 'waiting_human', 'running'].includes(item.status as string)) || (errorDesc && item.role === 'assistant' && item.content === null && !renderRuntime) || (item.role === 'assistant' && typeof item.meta_data?.error === 'string'), })}
                          />
                        )}
                        {item.role === 'assistant' && !isEnded && index === data.length - 1 && (
                          <WaitingModelResponse />
                        )}

                        {item.meta_data?.citations && item.meta_data?.citations.length > 0 &&
                          <Flex vertical gap={4} className="rb:mt-1! rb:pt-3! rb-border-t rb:mb-2!">
                            <div className="rb:font-medium">{t('memoryConversation.citations')}</div>
                            {item.meta_data?.citations?.map((citation: CitationItem, idx: number) => (
                              <Flex key={idx} align="center" gap={12}>
                                <div
                                  className="rb:text-blue-500 rb:leading-5 rb:underline rb:cursor-pointer"
                                  onClick={() => {
                                    const params = new URLSearchParams({ documentId: citation.document_id, parentId: citation.knowledge_id });
                                    window.open(`/#/knowledge-base/${citation.knowledge_id}/DocumentDetails?${params}`, '_blank');
                                  }}
                                >{citation.file_name}</div>

                                {citation.download_url &&
                                  <div className="rb:size-4 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/application/export.svg')]"
                                    onClick={() => handleDownload({ url: citation.download_url })}
                                  ></div>
                                }
                              </Flex>
                            ))}
                          </Flex>
                        }
                      </div>
                      {/* Bottom label (such as timestamp, username, etc.) */}
                      {(labelPosition === 'bottom' || item.meta_data?.audio_url || isSupportTools || isAlwaysShowAssistantTools) &&
                        <Flex gap={12} wrap align="center" justify={item.role === 'user' ? 'end' : 'start'} className={item.role === 'user' ? 'rb:mt-2!' : ''}>
                          {labelPosition === 'bottom' &&
                            <div className="rb:text-gray-600 rb:text-[12px] rb:leading-4 rb:font-regular">
                              {labelFormat(item)}
                            </div>
                          }
                          {item.meta_data?.audio_url && <>
                            {playingIndex !== item.meta_data?.audio_url && item.meta_data?.audio_status === 'pending'
                              ? <Spin />
                              : playingIndex !== item.meta_data?.audio_url
                                ? <SoundOutlined className={clsx("rb:cursor-pointer rb:size-5.5", {
                                  'rb:text-red-500': item.meta_data?.audio_status === 'error',
                                  'rb:hover:text-blue-500!': !item.meta_data?.audio_status || !['pending', 'error'].includes(item.meta_data?.audio_status)
                                })} onClick={() => handlePlay(item.meta_data?.audio_url, item.meta_data?.audio_status)} />
                                : <div
                                  className="rb:size-5.5 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/conversation/audio_ing.gif')]"
                                  onClick={() => handlePlay(item.meta_data?.audio_url, item.meta_data?.audio_status)}
                                />
                            }
                          </>}
                          {(isSupportTools || isAlwaysShowAssistantTools) && item.role === 'assistant' && !(!isEnded && index === data.length - 1) && !item.is_hidden_refresh && item.id && <>
                            {(index === data.length - 1 || isAlwaysShowAssistantTools) && !item.is_hidden_refresh && Array.isArray(vo) && vo.length > 1 && typeof item.version === 'number' && handleVersionChange &&
                              <Pagination
                                key={item.id}
                                size="small"
                                simple
                                pageSize={1}
                                current={item.version}
                                defaultCurrent={item.version}
                                total={vo.length}
                                onChange={(page: number) => handlePageChange(page, vo)}
                              />
                            }
                            {handleFeedback && <>
                              <Tooltip title={t('memoryConversation.like')}>
                                <div
                                  className={clsx("rb:size-4 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/conversation/like.svg')]", {
                                    "rb:bg-[url('@/assets/images/conversation/like_active.svg')]": item.feedback_type === 'like',
                                  })}
                                  onClick={() => handleFeedback?.('like', item?.id)}
                                ></div>
                              </Tooltip>
                              <Tooltip title={t('memoryConversation.dislike')}>
                                <div
                                  className={clsx("rb:size-4 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/conversation/like.svg')] rb:scale-y-[-1]", {
                                    "rb:bg-[url('@/assets/images/conversation/like_active.svg')]": item.feedback_type === 'dislike',
                                  })}
                                  onClick={() => handleFeedback?.('dislike', item?.id)}
                                ></div>
                              </Tooltip>
                            </>}
                            <Tooltip title={t('common.copy')}>
                              <div
                                className="rb:size-4.5 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/common/copy.svg')]"
                                onClick={() => handleCopy(item)}
                              ></div>
                            </Tooltip>
                            {handleFavorite && <>
                              <Tooltip title={item.is_favorited ? t('memoryConversation.unfavorite') : t('memoryConversation.favorite')}>
                                <div
                                  className={clsx("rb:size-4.5 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/conversation/favorite.svg')]", {
                                    "rb:bg-[url('@/assets/images/conversation/unfavorite.svg')]": item.is_favorited,
                                  })}
                                  onClick={() => handleFavorite?.(item?.id)}
                                ></div>
                              </Tooltip>
                            </>}
                            {(index === data.length - 1 || isAlwaysShowAssistantTools) && !item.is_hidden_refresh && regenerateMessages &&
                              <Tooltip title={t('memoryConversation.refresh')}>
                                <div
                                  className={clsx("rb:size-4 rb:bg-cover rb:bg-[url('@/assets/images/refresh_gray.svg')]", {
                                    'rb:cursor-pointer': !isNotSupportRegenerate,
                                    'rb:cursor-not-allowed rb:opacity-65': isNotSupportRegenerate
                                  })}
                                  onClick={() => handleRegenerateMessages(item, isNotSupportRegenerate)}
                                ></div>
                              </Tooltip>
                            }
                            {moreDropdownItems(item).length > 0
                              ? <MoreDropdown
                                items={moreDropdownItems(item)}
                              />
                              : null
                            }
                          </>}
                          {isSupportTools && item.role === 'user' &&
                            <Tooltip title={t('common.copy')}>
                              <div
                                className="rb:size-4.5 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/common/copy.svg')]"
                                onClick={() => handleCopy(item)}
                              ></div>
                            </Tooltip>
                          }
                          {isSupportTools && item.role === 'user' && item.id && deleteMsg &&
                            <Tooltip title={t('common.delete')}>
                              <div
                                className="rb:size-4.5 rb:cursor-pointer rb:bg-cover rb:bg-[url('@/assets/images/common/delete_big.svg')] rb:hover:bg-[url('@/assets/images/common/delete_red_big.svg')]"
                                onClick={() => deleteMsg(item)}
                              ></div>
                            </Tooltip>
                          }
                        </Flex>
                      }
                      {item.meta_data?.suggested_questions && item.meta_data?.suggested_questions?.length > 0 &&
                        <Flex wrap gap={8} className="rb:my-1!">
                          {item.meta_data?.suggested_questions?.map((question: string, idx: number) => (
                            <Button key={idx} size="small" className="rb:text-[12px]! rb:text-blue-500!"
                              onClick={() => onSend?.(question)}
                            >{question}</Button>
                          ))}
                        </Flex>
                      }
                    </div>
                    {/* User icon */}
                    {item.role === 'user' && userIcon}
                  </Flex>
                </>
              }
            </div>
          )})
      }
    </div>
  )
}

export default ChatContent
