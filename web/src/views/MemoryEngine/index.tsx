import { type FC } from 'react'
import { useParams } from 'react-router-dom'
import {
    DynamicWeightEngine, AssociationEngine,
    ConfidenceEngine,
    ConsolidationEvolutionEngine, PredictionEngineSettings, PredictionEngine,
    PreferenceEngine, SceneCommunityEngine, PersonalityAnchorEngine,
    SpatiotemporalEngine,
} from '@redbear/memory-brick'

import { request } from '@/utils/request'
import { handleSSE } from '@/utils/stream'
import PrivateWrap from '@/components/PrivateWrap'
import RetrievalEngine from '@/views/RetrievalEngine'

const MemoryEngine: FC = () => {
  const { type } = useParams()

  if (type === 'confidence-engine') {
      return <PrivateWrap>{() => <ConfidenceEngine request={request} />}</PrivateWrap>
  }

  if (type === 'retrieval-engine') {
      return <RetrievalEngine />
  }
  if (type === 'dynamic-weight-engine') {
      return <PrivateWrap>{() => <DynamicWeightEngine request={request} />}</PrivateWrap>
  }
  if (type === 'association-engine') {
      return <PrivateWrap>{() => <AssociationEngine request={request} />}</PrivateWrap>
  }
  if (type === 'consolidation-evolution-engine') {
      return <PrivateWrap>{() => <ConsolidationEvolutionEngine request={request} />}</PrivateWrap>
  }
  if (type === 'prediction-engine') {
      return <PrivateWrap>{() => <PredictionEngineSettings request={request} />}</PrivateWrap>
  }
  if (type === 'prediction-progress') {
      return <PrivateWrap>{() => <PredictionEngine handleSSE={handleSSE} request={request} />}</PrivateWrap>
  }
  if (type === 'preference-engine') {
      return <PrivateWrap>{() => <PreferenceEngine request={request} />}</PrivateWrap>
  }
  if (type === 'scene-community-engine') {
      return <PrivateWrap>{() => <SceneCommunityEngine request={request} />}</PrivateWrap>
  }
  if (type === 'personality-anchor') {
      return <PrivateWrap>{() => <PersonalityAnchorEngine request={request} />}</PrivateWrap>
  }
  if (type === 'spatiotemporal-engine') {
      return <PrivateWrap>{() => <SpatiotemporalEngine request={request} />}</PrivateWrap>
  }

  return null
}

export default MemoryEngine