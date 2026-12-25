/**
 * Model avatar/emblem: remote logo, inline brand SVG or type-toned fallback icon.
 */

import clsx from 'clsx';
import { Flex } from 'antd';

import { BRAND_SVGS } from '../brandIcons';
import { plazaCls } from '../plazaStyles';
import { resolveBrand } from '../plazaUtils';
import { getLogoUrl } from '../utils';
import ModelTypeIcon from './ModelTypeIcon';

export type EmblemSize = 'sm' | 'md' | 'lg';

const SIZE_CLASS: Record<EmblemSize, string> = {
  sm: plazaCls.iconEmblemSm,
  md: plazaCls.iconEmblemMd,
  lg: plazaCls.iconEmblemLg,
};

const SIZE_ICON: Record<EmblemSize, number> = { sm: 20, md: 22, lg: 26 };

const TONE_CLASS: Record<string, string> = {
  omni: 'rb:border-[#6366f138] rb:bg-[#6366f114] rb:text-[#4f46e5]',
  multimodal: 'rb:border-[#6366f138] rb:bg-[#6366f114] rb:text-[#4f46e5]',
  llm: 'rb:border-[#e5e7ec] rb:bg-[#f4f5f7] rb:text-[#171719]',
  embedding: 'rb:border-[#9c6fff38] rb:bg-[#9c6fff14] rb:text-[#7c4dff]',
  rerank: 'rb:border-[#155eef33] rb:bg-[#155eef12] rb:text-[#155eef]',
  image: 'rb:border-[#0ea5e938] rb:bg-[#0ea5e914] rb:text-[#0284c7]',
  vision: 'rb:border-[#0ea5e938] rb:bg-[#0ea5e914] rb:text-[#0284c7]',
  asr: 'rb:border-[#ff8a4c3d] rb:bg-[#ff8a4c17] rb:text-[#ea580c]',
  audio: 'rb:border-[#ff8a4c3d] rb:bg-[#ff8a4c17] rb:text-[#ea580c]',
  video: 'rb:border-[#369f2138] rb:bg-[#369f2114] rb:text-[#2b8a1e]',
};

interface ModelEmblemProps {
  type?: string;
  name?: string;
  logo?: string;
  provider?: string;
  size?: EmblemSize;
}

const ModelEmblem = ({ type, name, logo, provider, size = 'md' }: ModelEmblemProps) => {
  /** Provider icon from an explicit logo/provider name (e.g. dashscope / gpustack). */
  const providerIcon = getLogoUrl(logo) ?? getLogoUrl(provider);
  const brand = resolveBrand(logo || undefined, name || undefined) || resolveBrand(provider || undefined);
  const brandClasses = clsx(plazaCls.iconEmblem, plazaCls.iconEmblemBrand, SIZE_CLASS[size]);
  const toneClasses = clsx(
    plazaCls.iconEmblem,
    SIZE_CLASS[size],
    TONE_CLASS[String(type || '').toLowerCase()]
      || 'rb:border-[#ebebeb] rb:bg-[#f7f8fa] rb:text-[#171719]',
  );

  if (logo && logo.startsWith('http')) {
    return (
      <span className={brandClasses} aria-hidden="true">
        <img src={logo} alt="" className={plazaCls.iconEmblemImg} />
      </span>
    );
  }

  if (providerIcon) {
    return (
      <span className={brandClasses} aria-hidden="true">
        <img src={providerIcon} alt="" className={plazaCls.iconEmblemImg} />
      </span>
    );
  }

  if (brand) {
    return (
      <span className={brandClasses} aria-hidden="true">
        <Flex
          component="span"
          align="center"
          justify="center"
          className="rb:leading-none!"
          style={{ fontSize: SIZE_ICON[size] }}
          dangerouslySetInnerHTML={{ __html: BRAND_SVGS[brand] }}
        />
      </span>
    );
  }

  return (
    <span className={toneClasses} aria-hidden="true">
      <ModelTypeIcon type={type} />
    </span>
  );
};

export default ModelEmblem;
