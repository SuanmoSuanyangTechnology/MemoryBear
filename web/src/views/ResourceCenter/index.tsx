import { useSearchParams } from 'react-router-dom';

import Skills from '@/views/Skills';
import Tools from '@/views/ToolManagement';
import Applications from './Applications';
import { ResourceCenterOntology } from '@redbear/memory-brick';
import PrivateWrap from '@/components/PrivateWrap'
import { request } from '@/utils/request';
import { usePermission } from '@/hooks/usePermission';
import PageEmpty from '@/components/Empty/PageEmpty';

type ResourceType = 'apps' | 'skills' | 'tools' | 'ontologies';
const resourceTypes: ResourceType[] = ['apps', 'skills', 'tools', 'ontologies'];
function getResourceType(value: string | null): ResourceType {
  return resourceTypes.find(type => type === value) ?? 'apps';
}

/** Resource center tab → tab permission code */
const resourceTabPermissionCode: Record<ResourceType, string> = {
  apps: 'business.resources:app',
  skills: 'business.resources:skill',
  tools: 'business.resources:tool',
  ontologies: 'business.resources:ontology',
};

/** Browse tenant resources; applications use an isolated mock catalog. */
const ResourceCenter = () => {
  const [params] = useSearchParams();
  const { hasTab } = usePermission();
  const type = getResourceType(params.get('type'));

  // Show an empty page when the current tab (or all tabs) lack permission
  if (!hasTab(resourceTabPermissionCode[type])) {
    return <PageEmpty />;
  }

  if (type === 'skills') return <Skills />;
  if (type === 'tools') return <Tools />;
  if (type === 'ontologies') return (
    <PrivateWrap>
      {() => (<ResourceCenterOntology request={request} />)}
    </PrivateWrap>
  )
  return <Applications />;
}

export default ResourceCenter