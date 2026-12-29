import { useMemo, type FC } from 'react'
import { useNavigate } from 'react-router-dom'
import { OntologyManagement, type OntologyManagementRequest } from '@redbear/memory-brick'

import { request, type RawResponseConfig } from '@/utils/request'
import { handleSSE } from '@/utils/stream'
import PrivateWrap from '@/components/PrivateWrap'
import { useUser } from '@/store/user'

const SCENE_REVISION_HEADER = 'x-scene-revision'

const headerValue = (headers: unknown, name: string) => {
  const source = headers as Record<string, unknown> | undefined
  if (!source) return undefined
  return source[name] ?? source[name.toUpperCase()] ?? source[name.toLowerCase()]
}

/**
 * 本体工程组件以 (url, params, headers) 调用宿主 request，且需要读取
 * X-Scene-Revision 响应头作为并发修订号；这里把 web 的 request 适配成该契约。
 */
const createOntologyRequest = (): OntologyManagementRequest => ({
  get: (url, params) =>
    request
      .get<unknown>(url, params, { rawResponse: true } as RawResponseConfig)
      .then((response) => {
        const raw = response as
          | { data?: { data?: unknown } | unknown; headers?: unknown }
          | undefined
        // 非信封响应时拦截器已直接返回业务数据
        if (!raw || typeof raw !== 'object' || !('headers' in raw)) return raw
        const body = raw.data as { code?: number; data?: unknown } | undefined
        const data = body && typeof body === 'object' && 'code' in body ? body.data : body
        const revision = Number(headerValue(raw.headers, SCENE_REVISION_HEADER))
        if (
          data &&
          typeof data === 'object' &&
          !Array.isArray(data) &&
          Number.isFinite(revision) &&
          revision > 0
        ) {
          return { ...(data as Record<string, unknown>), revision }
        }
        return data
      }),
  post: (url, params, headers) => request.post(url, params, headers ? { headers } : undefined),
  delete: (url, params, headers) =>
    request.delete(url, { params, ...(headers ? { headers } : {}) }),
  stream: handleSSE,
})

const OntologyPage: FC = () => {
  const navigate = useNavigate()
  const { user, storageType } = useUser()
  const ontologyRequest = useMemo(createOntologyRequest, [])

  if (storageType !== 'neo4j') return null

  return (
    <PrivateWrap>
      {() => (
        <OntologyManagement
          request={ontologyRequest}
          onOpenResourceCenter={user?.role === 'member'
            ? undefined
            : () => {
              // Space members are not allowed to jump to the resource center
              if (user?.role === 'member') return
              navigate('/resources?type=ontologies')
            }
          }
        />
      )}
    </PrivateWrap>
  )
}

export default OntologyPage
