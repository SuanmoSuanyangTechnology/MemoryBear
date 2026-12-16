/**
 * Relationship Network Component
 * Displays memory relationship graph with node details
 * Interactive force-directed graph visualization
 */

import React, { useMemo, useEffect, useState, useCallback, useRef, forwardRef, useImperativeHandle, type Dispatch, type SetStateAction } from 'react'
import { useTranslation } from 'react-i18next'
import { useParams, useNavigate } from 'react-router-dom'
import { Flex, type SegmentedProps, Button } from 'antd'
import clsx from 'clsx'

import { memoryNodeIds, type MemorySelection } from '../memoryHighlight'
import type { GraphData, Node as GraphNode, PerceptualNodeProperties } from '../types'
import type { CommunityD3Node, RawCommunityNode } from '@/components/D3Graph/types'
import {
  getMemorySearchEdges,
} from '@/api/memory'
import GraphNetworkChart from '@/components/Charts/GraphNetworkChart'
import type { Node, Edge, EdgeClickData } from '@/components/Charts/GraphNetworkChart/types'
import CommunityNetwork from './CommunityNetwork'
import PageTabs from '@/components/PageTabs'
import NodeDetailPanel from './NodeDetailPanel'
import ForgetMemoryConfirmModal, { type ForgetMemoryConfirmModalRef } from './ForgetMemoryConfirmModal'

interface RelationshipNetworkProps {
  memorySelection: MemorySelection | null;
  setMemorySelection: Dispatch<SetStateAction<MemorySelection | null>>;
  regionId: string | null;
  selectedKey: string | null;
  setRegionId: Dispatch<SetStateAction<string | null>>;
  setSelectedKey: Dispatch<SetStateAction<string | null>>;
  setBrainMemories: Dispatch<SetStateAction<string[]>>;
  refresh: () => void;
  selectNodeId: string | null;
}
export interface RelationshipNetworkRef {
  reset: () => void;
  focusMemory: (selection: MemorySelection) => void;
}
interface NodeTypeStyle {
  category: number;
  color: string;
}

const NODE_TYPE_STYLES = {
  AssistantOriginal: { category: 0, color: '#155EEF' },
  AssistantPruned: { category: 1, color: '#02AFD5' },
  Chunk: { category: 2, color: '#FF5D34' },
  Dialogue: { category: 3, color: '#6473E9' },
  ExtractedEntity: { category: 4, color: '#369F21' },
  Perceptual: { category: 5, color: '#4DA8FF' },
  Statement: { category: 6, color: '#C86AFF' },
  Conversation: { category: 7, color: '#F7BA1E' },
  MemorySummary: { category: 8, color: '#5B6167' },
} as Record<GraphNode['label'], NodeTypeStyle>

const UNKNOWN_NODE_TYPE_STYLE: NodeTypeStyle = { category: 0, color: '#A8ABB2' }

const getNodeTypeStyle = (nodeType: string): NodeTypeStyle =>
  NODE_TYPE_STYLES[nodeType as GraphNode['label']] || UNKNOWN_NODE_TYPE_STYLE

const RelationshipNetwork = forwardRef<RelationshipNetworkRef, RelationshipNetworkProps>(({ memorySelection, setMemorySelection, regionId, selectedKey, setRegionId, setBrainMemories, setSelectedKey, refresh, selectNodeId }, ref) => {
  const { t } = useTranslation()
  const { id } = useParams()
  const [nodes, setNodes] = useState<Node[]>([])
  const [links, setLinks] = useState<Edge[]>()
  const [categories, setCategories] = useState<{ name: string; value: number; }[]>([])
  const [selectedNode, setSelectedNode] = useState<GraphNode | RawCommunityNode | CommunityD3Node | EdgeClickData | null>(null)
  // 双向边当前选中的半边方向
  const [activeEdgeDirection, setActiveEdgeDirection] = useState<'a_to_b' | 'b_to_a' | null>(null)
  // 边详情面板中当前激活的关系下标
  const [activeRelationIndex, setActiveRelationIndex] = useState(0)
  // const [fullScreen, setFullScreen] = useState<boolean>(false)
  const navigate = useNavigate()
  const [activeTab, setActiveTab] = useState<SegmentedProps['value']>('relationshipNetwork')
  const [loading, setLoading] = useState(true)

  const highlightedIds = useMemo(
    () => memorySelection ? memoryNodeIds(nodes, memorySelection.types) : undefined,
    [memorySelection, nodes]
  )
  const edgeAbortRef = useRef<AbortController | null>(null)
  const forgetModalRef = useRef<ForgetMemoryConfirmModalRef>(null)

  /** Open the confirmation dialog to manually forget the currently selected node. */
  const handleForget = () => {
    if (!id || !selectedNode) return
    const nodeId = selectedNode.id
    forgetModalRef.current?.handleOpen({
      endUserId: id,
      nodeId,
      nodeLabel: (selectedNode as GraphNode).label,
      name: (selectedNode as GraphNode).name || `${t(`userMemory.${(selectedNode as GraphNode).caption}`)}_${nodeId.slice(-5)}`,
      relations: (selectedNode as Node).properties?.associative_memory || 0,
      associated: (selectedNode as Node).properties?.associative_memory || 0,
    })
  }

  /** Fetch relationship network data */
  const getEdgeData = useCallback(() => {
    if (!id) return
    edgeAbortRef.current?.abort()
    const controller = new AbortController()
    edgeAbortRef.current = controller
    setSelectedNode(null)
    setLoading(true)
    getMemorySearchEdges(id, { signal: controller.signal }).then((res) => {
      if (controller.signal.aborted) return
      const { nodes, edges, statistics } = res as GraphData
      const curNodes: Node[] = []

      // Calculate connection count for each node
      const connectionCount: Record<string, number> = {}
      edges.forEach((edge: Edge) => {
        connectionCount[`${edge.node_a}_${edge.node_b}`] = (connectionCount[`${edge.node_a}_${edge.node_b}`] || 0) + 1
        connectionCount[`${edge.node_b}_${edge.node_a}`] = (connectionCount[`${edge.node_b}_${edge.node_a}`] || 0) + 1
      })

      // Process node data
      nodes.forEach(node => {
        const connections = connectionCount[node.id] || 0
        const nodeTypeStyle = getNodeTypeStyle(node.label)

        // Get display name based on node type
        let displayName = ''
        switch (node.label) {
          // case 'Statement':
          //   displayName = 'statement' in node.properties ? node.properties.statement?.slice(0, 5) || '' : ''
          //   break
          case 'ExtractedEntity':
            displayName = 'name' in node.properties && typeof node.properties.name === 'string' ? node.properties.name || '' : ''
            break
          // default:
          //   displayName = 'content' in node.properties ? node.properties.content?.slice(0, 5) || '' : ''
          //   break
        }
        let symbolSize = 0
        if (connections <= 1) {
          symbolSize = 30
        } else if (connections <= 10) {
          symbolSize = 40
        } else if (connections <= 15) {
          symbolSize = 50
        } else if (connections <= 20) {
          symbolSize = 60
        } else {
          symbolSize = 70
        }

        curNodes.push({
          ...node,
          name: displayName,
          category: nodeTypeStyle.category,
          itemStyle: { color: nodeTypeStyle.color },
          symbolSize: symbolSize, // Adjust node size based on connection count
        })
      })

      // Create mapping from node ID to label
      const nodeIdToLabel: Record<string, string> = {}
      nodes.forEach(node => {
        nodeIdToLabel[node.id] = node.label
      })

      // Set categories
      const curCategories = Object.keys(statistics.node_types).map(type => ({ name: type, value: (statistics as GraphData['statistics']).node_types[type] || 0 }))

      setNodes(curNodes)
      setLinks(edges)
      setCategories(curCategories)
    }).catch(() => {
      if (controller.signal.aborted) return
      setNodes([])
      setLinks([])
      setCategories([])
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false)
    })
  }, [id])
  useEffect(() => {
    if (!id) return
    getEdgeData()
    return () => { edgeAbortRef.current?.abort() }
  }, [id])

  /** Navigate to full graph view */
  const handleViewAll = () => {
    if (!selectedNode) return
    const params = new URLSearchParams({
      nodeId: selectedNode.id,
      nodeLabel: (selectedNode as GraphNode).label,
      nodeName: (selectedNode as Node).name || ''
    })
    navigate(`/user-memory/detail/${id}/GRAPH?${params.toString()}`)
  }
  const handleChangeTab = (tab: SegmentedProps['value']) => {
    if (tab === 'communityNetwork') {
      edgeAbortRef.current?.abort()
      setNodes([])
      setLinks([])
      setCategories([])
      setSelectedNode(null)
      setLoading(false)
    } else {
      getEdgeData()
    }
    setActiveTab(tab)
    handleReset()
  }

  const [fileSize, setFileSize] = useState<string>('')
  useEffect(() => {
    setActiveRelationIndex(0)
    setActiveEdgeDirection(null)
    setFileSize('')
    if (selectedNode) {
      setSelectedCategory(null)
    }
    const properties: PerceptualNodeProperties = (selectedNode as GraphNode)?.properties as PerceptualNodeProperties || {}
    if (selectedNode && (selectedNode as Node).type !== 'edge' && 'file_path' in properties && properties.file_path) {
      fetch(properties.file_path, { method: 'HEAD' })
        .then(r => {
          const bytes = Number(r.headers.get('content-length'))
          if (!bytes) return
          setFileSize(bytes < 1024 * 1024
            ? `${(bytes / 1024).toFixed(1)} KB`
            : `${(bytes / 1024 / 1024).toFixed(1)} MB`)
        })
        .catch(() => {})
    }
  }, [selectedNode])
  const handleDownload = () => {
    if (!((selectedNode as GraphNode)?.properties as PerceptualNodeProperties)?.file_path) return
    window.open(((selectedNode as GraphNode)?.properties as PerceptualNodeProperties)?.file_path, '_blank')
  }

  const [selectedCategory, setSelectedCategory] = useState<string | null>(null)
  const handleClickCategory = (category: string | null) => {
    setMemorySelection(null)
    setSelectedNode(null)
    setSelectedCategory(prev => category === prev ? null : category)
  }
  const handleClickNode = useCallback((node: GraphNode) => {
    setMemorySelection(null)
    setSelectedCategory(null)
    setSelectedNode(node)
  }, [setMemorySelection])

  useEffect(() => {
    if (selectNodeId) {
      setSelectedNode(nodes.find(node => node.id === selectNodeId) as GraphNode)
    } else {
      setSelectedNode(null)
    }
  }, [nodes, selectNodeId])
  const handleReset = () => {
    setMemorySelection(null)
    setActiveRelationIndex(0)
    setActiveEdgeDirection(null)
    setSelectedNode(null)
    setSelectedCategory(null)
    setRegionId(null)
    setBrainMemories([])
    setSelectedKey(null)
  }

  // Focusing a card must not expand a previously selected node's neighbors.
  useImperativeHandle(ref, () => ({
    reset: () => setSelectedNode(null),
    focusMemory: ({ types }) => {
      setSelectedNode(null)
      setSelectedCategory(null)
      // Episodic memories are grouped scenes, not relationship graph entities.
      const tab = types.length === 1 && types[0] === 'EPISODIC_MEMORY' ? 'communityNetwork' : 'relationshipNetwork'
      if (activeTab !== tab) handleChangeTab(tab)
    },
  }))
  return (
    <div className="rb:h-full rb:relative rb:z-1">
      <div className="rb:absolute rb:z-111 rb:bottom-10 rb:left-[calc(50%-96px)] rb:transition-transform-[translateX(-50%]">
        <PageTabs
          value={activeTab}
          options={['relationshipNetwork', 'communityNetwork'].map(value => ({
            value,
            label: t(`userMemory.${value}`)
          }))}
          onChange={handleChangeTab}
          className=""
        />
      </div>
      {activeTab === 'communityNetwork'
        ? <CommunityNetwork
            highlightScenes={!!memorySelection}
            onSelectCommunity={community => { setMemorySelection(null); setSelectedNode(community) }}
            onSelectNode={node => { setMemorySelection(null); setSelectedNode(node) }}
            selectedNodeId={selectedNode && 'community' in selectedNode ? selectedNode.id : null}
            selectedCommunityId={selectedNode && 'scenes' in selectedNode ? selectedNode.id : null}
          />
        : <div className="rb:absolute rb:inset-0">
          {categories.length > 0 &&
            <Flex gap={24} align="center" justify="space-between" wrap={false}
              className={clsx('rb:absolute! rb:z-999 rb:top-4 rb:bg-[#FFFFFF] rb:rounded-xl rb:py-2! rb:px-3!', {
                'rb:w-full': !selectedNode && !selectedKey,
                'rb:w-[calc(100%-412px)]': selectedNode,
                'rb:left-103 rb:w-[calc(100%-412px)]': selectedKey && selectedKey !== 'rank',
                'rb:left-0': !selectedKey,
                'rb:left-103 rb:w-[calc(100%-824px)]': (selectedKey && selectedKey !== 'rank') && selectedNode,
              })}
            >
              <Flex wrap gap={8}>
                {categories.map((item) => (
                  <Flex
                    key={item.name}
                    gap={4}
                    align="center"
                    className={clsx("rb:cursor-pointer rb:px-2! rb:py-1! rb:rounded-full rb:text-[12px] rb:leading-4 rb:text-gray-950", {
                      'rb:border rb:border-primary-600': selectedCategory === item.name,
                      'rb-border': selectedCategory !== item.name
                    })}
                    onClick={() => handleClickCategory(item.name)}
                  >
                    <div className={clsx(`rb:size-1.25 rb:rounded-full rb:mr-2`)}
                      style={{ backgroundColor: getNodeTypeStyle(item.name).color }}
                    ></div>
                    {t(`userMemory.${item.name}`)}
                    <div className="rb:px-1 rb:rounded-full rb:bg-gray-100 rb:text-[10px] rb:h-3.5">{item.value}</div>
                  </Flex>
                ))}
              </Flex>
              <Button onClick={() => handleReset()}>{t('userMemory.resetView')}</Button>
            </Flex>
          }
          {memorySelection && !loading && (
            <div role="status" className="rb:absolute rb:z-111 rb:bottom-22 rb:left-1/2 rb:-translate-x-1/2 rb:flex rb:items-center rb:gap-3 rb:rounded-full rb:bg-white rb:px-4 rb:py-2 rb:shadow-sm rb:text-sm">
              {t(`userMemory.${memorySelection.key}`)} · {highlightedIds?.size
                ? t('userMemory.highlightedNodes', { count: highlightedIds.size })
                : t(memorySelection.key === 'FORGET_MEMORY' && memorySelection.types.length
                  ? 'userMemory.forgottenNodesRemoved' : 'userMemory.noMatchingNodes')}
              <button type="button" className="rb:cursor-pointer rb:text-[#155EEF]" onClick={() => setMemorySelection(null)}>
                {t('userMemory.clearHighlight')}
              </button>
            </div>
          )}
          <GraphNetworkChart
            highlightedIds={highlightedIds}
            nodes={nodes}
            links={links || []}
            onNodeClick={handleClickNode as any}
            selectedNodeId={selectedNode?.id}
            selectedCategory={selectedCategory}
            activeEdgeDirection={activeEdgeDirection}
            activeRelationIndex={activeRelationIndex}
            regionId={regionId}
            loading={loading}
          />
        </div>
      }
      {selectedNode &&
        <NodeDetailPanel
          selectedNode={selectedNode}
          nodes={nodes}
          activeTab={activeTab}
          activeRelationIndex={activeRelationIndex}
          fileSize={fileSize}
          onActiveIndexChange={setActiveRelationIndex}
          onRelationChange={(_, direction) => setActiveEdgeDirection(direction)}
          onClose={() => setSelectedNode(null)}
          onDownload={handleDownload}
          onForget={handleForget}
          onViewAll={handleViewAll}
        />
      }
      <ForgetMemoryConfirmModal
        ref={forgetModalRef}
        onSuccess={() => {
          setSelectedNode(null)
          getEdgeData()
          refresh()
        }}
      />
    </div>
  )
})
/** Use React.memo to avoid unnecessary renders */
export default React.memo(RelationshipNetwork)
