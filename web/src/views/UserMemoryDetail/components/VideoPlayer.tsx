/** Video player: click thumbnail to play fullscreen, with poster support and fallback when playback fails. */
import { type FC, useEffect, useRef, useState } from 'react'
import { Flex } from 'antd';
import { CloseOutlined } from '@ant-design/icons'
import { useTranslation } from 'react-i18next'

/** Video player props. */
interface VideoPlayerProps {
  src: string
  /** Optional video poster URL */
  poster?: string
}

/**
 * VideoPlayer – video preview shared by perceptual memory and graph nodes.
 * Shows the first frame/poster with a centered play icon; clicking plays fullscreen.
 * If the browser cannot decode the stream or playback fails, shows the poster with a fallback tip instead of a black screen.
 */
const VideoPlayer: FC<VideoPlayerProps> = ({ src, poster }) => {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const [playbackError, setPlaybackError] = useState(false)
  const videoRef = useRef<HTMLVideoElement>(null)

  useEffect(() => {
    setPlaybackError(false)
  }, [src])

  const handleOpen = () => {
    setPlaybackError(false)
    setOpen(true)
  }

  const handleClose = () => {
    videoRef.current?.pause()
    setOpen(false)
  }

  return (
    <>
      {/* Thumbnail with play overlay */}
      <div
        className="rb:relative rb:w-full rb:h-45 rb:rounded-xl rb:overflow-hidden rb:cursor-pointer rb:group rb:bg-gray-900"
        onClick={handleOpen}
      >
        <video
          src={src}
          poster={poster}
          preload="metadata"
          className="rb:w-full rb:h-full rb:object-cover"
        />
        <Flex align="center" justify="center" className="rb:absolute rb:inset-0 rb:bg-black/20 rb:transition-colors rb:group-hover:bg-black/30">
          <Flex align="center" justify="center" className="rb:size-10 rb:rounded-full rb:bg-white/80">
            <svg width="18" height="18" viewBox="0 0 18 18" fill="none">
              <path d="M5 3.5L14.5 9L5 14.5V3.5Z" fill="#171719" />
            </svg>
          </Flex>
        </Flex>
      </div>

      {/* Fullscreen modal */}
      {open && (
        <Flex
          align="center"
          justify="center"
          className="rb:fixed rb:inset-0 rb:z-1200 rb:bg-black/80"
          onClick={handleClose}
        >
          <button type="button" className="ant-image-preview-close" onClick={handleClose}>
            <CloseOutlined />
          </button>
          {playbackError ? (
            <Flex
              vertical
              gap={12}
              align="center"
              className="rb:bg-white rb:rounded-xl rb:p-6 rb:max-w-120 rb:w-[90vw] rb:text-center"
              onClick={(event) => event.stopPropagation()}
            >
              {poster && (
                <img src={poster} alt="" className="rb:w-full rb:rounded-lg rb:mb-4 rb:object-cover" />
              )}
              <div className="rb:text-[13px] rb:text-gray-600">
                {t('perceptualDetail.videoPlaybackFallback')}
              </div>
            </Flex>
          ) : (
            <video
              ref={videoRef}
              src={src}
              poster={poster}
              controls
              autoPlay
              onError={() => setPlaybackError(true)}
              className="rb:max-w-[90vw] rb:max-h-[90vh] rb:rounded-xl"
              onClick={(event) => event.stopPropagation()}
            />
          )}
        </Flex>
      )}
    </>
  )
}

export default VideoPlayer
