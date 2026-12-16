import type { Node } from '@/components/Charts/GraphNetworkChart/types'

export interface MemorySelection {
  key: string
  // Only include types with a positive count, including for the long-term group.
  types: string[]
}

type MemoryNode = Pick<Node, 'id' | 'label' | 'properties'>

// Match graph projections, never the localized caption, a count, or a node's neighbors.
// Source counts (e.g. conversations) need not equal the number of visible nodes.
function matchesMemory(type: string, { label, properties }: MemoryNode) {
  switch (type) {
    case 'PERCEPTUAL_MEMORY':
      return label === 'Perceptual'
    case 'WORKING_MEMORY':
      return label === 'Dialogue' || label === 'Conversation'
    case 'EMOTIONAL_MEMORY':
      return label === 'Statement' && !!properties.emotion_type
    case 'SHORT_TERM_MEMORY':
      return label === 'Statement' && properties.is_short_term === true
    case 'IMPLICIT_MEMORY':
      return label === 'Preference'
    case 'EXPLICIT_MEMORY':
      return (label === 'ExtractedEntity' && properties.is_explicit_memory === true)
        || (label === 'MemorySummary' && typeof properties.content === 'string'
          && !!properties.content.trim() && !properties.content.includes('MemorySummaryChunk'))
    default:
      // Forgotten nodes are no longer in the live graph.
      return false
  }
}

export function memoryNodeIds(nodes: MemoryNode[], types: string[]) {
  return new Set(nodes.filter(node => types.some(type => matchesMemory(type, node))).map(node => node.id))
}
