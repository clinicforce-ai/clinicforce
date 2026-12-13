import { useCallback, useEffect, useRef, useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import {
  ChevronLeft,
  ChevronRight,
  FileDown,
  Maximize2,
  Minimize2,
  Minus,
  Plus,
  X,
} from 'lucide-react'
import type { PDFDocumentLoadingTask, PDFDocumentProxy, RenderTask } from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import {
  issueFileDownloadUrl,
  issueFilePreviewUrl,
  type IssueFile,
} from '../../services/api/prebooking-issues'
import './issue-attachment-viewer.css'

const BROWSER_IMAGES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/bmp'])

type Props = { issueId: string; file: IssueFile; onClose: () => void }

export default function IssueAttachmentViewer({ issueId, file, onClose }: Props) {
  const [expanded, setExpanded] = useState(false)
  const [zoom, setZoom] = useState(100)
  const [page, setPage] = useState(1)
  const [pageDraft, setPageDraft] = useState('1')
  const [document, setDocument] = useState<PDFDocumentProxy | null>(null)
  const [loading, setLoading] = useState(true)
  const [rendering, setRendering] = useState(false)
  const [error, setError] = useState('')
  const [stageWidth, setStageWidth] = useState(0)
  const [imageWidth, setImageWidth] = useState(0)
  const stageRef = useRef<HTMLDivElement | null>(null)
  const observerRef = useRef<ResizeObserver | null>(null)
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const image = BROWSER_IMAGES.has(file.content_type)
  const previewUrl = issueFilePreviewUrl(issueId, file.id)
  const downloadUrl = issueFileDownloadUrl(issueId, file.id)

  useEffect(() => {
    if (image) {
      queueMicrotask(() => setLoading(false))
      return
    }
    let active = true
    let task: PDFDocumentLoadingTask | undefined
    import('pdfjs-dist')
      .then((pdfjs) => {
        if (!active) return
        pdfjs.GlobalWorkerOptions.workerSrc = workerUrl
        // Converted Office previews are generated per request, so keep one download per view.
        task = pdfjs.getDocument({ url: previewUrl, withCredentials: true, disableRange: true })
        return task.promise
      })
      .then((loaded) => {
        if (active && loaded) {
          setDocument(loaded)
          setLoading(false)
        }
      })
      .catch(() => {
        if (active) {
          setError('Preview unavailable. You can download the original file.')
          setLoading(false)
        }
      })
    return () => {
      active = false
      void task?.destroy()
    }
  }, [image, previewUrl])

  const attachStage = useCallback((stage: HTMLDivElement | null) => {
    observerRef.current?.disconnect()
    stageRef.current = stage
    if (!stage) return
    const measure = () => setStageWidth(stage.clientWidth)
    observerRef.current = new ResizeObserver(measure)
    observerRef.current.observe(stage)
    measure()
  }, [])

  useEffect(() => () => observerRef.current?.disconnect(), [])

  useEffect(() => {
    if (!document || !stageWidth || image) return
    let active = true
    let task: RenderTask | undefined
    queueMicrotask(() => {
      if (active) setRendering(true)
    })
    document
      .getPage(page)
      .then((pdfPage) => {
        if (!active || !canvasRef.current) return
        const base = pdfPage.getViewport({ scale: 1 })
        const width = Math.max(220, stageWidth - 48)
        const scale = ((width / base.width) * zoom) / 100
        const viewport = pdfPage.getViewport({ scale })
        const ratio = Math.max(
          1,
          Math.min(
            window.devicePixelRatio || 1,
            2,
            Math.sqrt(16_000_000 / (viewport.width * viewport.height)),
          ),
        )
        const canvas = canvasRef.current
        const context = canvas.getContext('2d')
        if (!context) throw new Error('Canvas is unavailable')
        canvas.width = Math.floor(viewport.width * ratio)
        canvas.height = Math.floor(viewport.height * ratio)
        canvas.style.width = `${viewport.width}px`
        canvas.style.height = `${viewport.height}px`
        task = pdfPage.render({
          canvas,
          canvasContext: context,
          viewport,
          transform: [ratio, 0, 0, ratio, 0, 0],
        })
        return task.promise
      })
      .then(() => {
        if (active) setRendering(false)
      })
      .catch((caught: unknown) => {
        if (active && !(caught instanceof Error && caught.name === 'RenderingCancelledException')) {
          setError('This page could not be displayed. You can download the original file.')
          setRendering(false)
        }
      })
    return () => {
      active = false
      task?.cancel()
    }
  }, [document, expanded, image, page, stageWidth, zoom])

  function goToPage(value: number) {
    const next = Math.max(1, Math.min(document?.numPages || 1, value))
    setPage(next)
    setPageDraft(String(next))
    stageRef.current?.scrollTo({ top: 0, left: 0 })
  }

  function commitPage() {
    const parsed = Number(pageDraft)
    if (Number.isInteger(parsed)) goToPage(parsed)
    else setPageDraft(String(page))
  }

  function frame(isExpanded: boolean) {
    return (
      <div className={`issue-viewer ${isExpanded ? 'is-expanded' : ''}`}>
        <div className="issue-viewer-topbar">
          <div className="issue-viewer-heading">
            <strong title={file.filename}>{isExpanded ? file.filename : 'Preview'}</strong>
            <span>
              {image ? 'Image' : 'Document'} ·{' '}
              {isExpanded ? 'Full view' : 'Use Expand for a larger view'}
            </span>
          </div>
          <div className="issue-viewer-top-actions">
            {isExpanded && (
              <a href={downloadUrl}>
                <FileDown size={17} /> Download
              </a>
            )}
            <button
              type="button"
              onClick={() => setExpanded(!isExpanded)}
              aria-label={isExpanded ? 'Exit expanded view' : 'Maximize preview'}
            >
              {isExpanded ? <Minimize2 size={18} /> : <Maximize2 size={18} />}
              <span>{isExpanded ? 'Exit full view' : 'Maximize'}</span>
            </button>
            <button
              type="button"
              onClick={() => (isExpanded ? setExpanded(false) : onClose())}
              aria-label={isExpanded ? 'Close expanded view' : 'Close preview'}
            >
              <X size={18} />
              <span className="issue-viewer-close-label">Close</span>
            </button>
          </div>
        </div>
        <div className="issue-viewer-toolbar" aria-label="Preview controls">
          {!image && document && (
            <div className="issue-viewer-pages">
              <button
                type="button"
                aria-label="Previous page"
                disabled={page <= 1}
                onClick={() => goToPage(page - 1)}
              >
                <ChevronLeft size={18} />
              </button>
              <label>
                Page{' '}
                <input
                  type="number"
                  min={1}
                  max={document.numPages}
                  value={pageDraft}
                  onChange={(event) => setPageDraft(event.target.value)}
                  onBlur={commitPage}
                  onKeyDown={(event) => event.key === 'Enter' && commitPage()}
                />
                <span>of {document.numPages}</span>
              </label>
              <button
                type="button"
                aria-label="Next page"
                disabled={page >= document.numPages}
                onClick={() => goToPage(page + 1)}
              >
                <ChevronRight size={18} />
              </button>
            </div>
          )}
          <div className="issue-viewer-zoom">
            <button
              type="button"
              aria-label="Zoom out"
              disabled={zoom <= 50}
              onClick={() => setZoom((current) => Math.max(50, current - 25))}
            >
              <Minus size={18} />
            </button>
            <span aria-live="polite">{zoom}%</span>
            <button
              type="button"
              aria-label="Zoom in"
              disabled={zoom >= 250}
              onClick={() => setZoom((current) => Math.min(250, current + 25))}
            >
              <Plus size={18} />
            </button>
            <button type="button" className="issue-viewer-fit" onClick={() => setZoom(100)}>
              Fit width
            </button>
          </div>
        </div>
        <div className="issue-viewer-stage" ref={attachStage}>
          {loading && (
            <p role="status" className="issue-viewer-message">
              Loading preview…
            </p>
          )}
          {error && (
            <p role="alert" className="issue-viewer-message">
              {error}
            </p>
          )}
          {image && !error && (
            <img
              src={previewUrl}
              alt={file.filename}
              style={{
                width:
                  imageWidth && stageWidth
                    ? `${(Math.min(imageWidth, stageWidth - 48) * zoom) / 100}px`
                    : undefined,
              }}
              onLoad={(event) => setImageWidth(event.currentTarget.naturalWidth)}
              onError={() => setError('Preview unavailable. You can download the original file.')}
            />
          )}
          {!image && document && !error && (
            <canvas
              ref={canvasRef}
              aria-label={`Page ${page} of ${document.numPages}`}
              role="img"
            />
          )}
          {rendering && !error && (
            <span className="issue-viewer-rendering" role="status">
              Rendering page…
            </span>
          )}
        </div>
      </div>
    )
  }

  return (
    <Dialog.Root open={expanded} onOpenChange={setExpanded}>
      {!expanded && frame(false)}
      <Dialog.Portal>
        <Dialog.Overlay className="issue-viewer-overlay" />
        <Dialog.Content className="issue-viewer-dialog" aria-describedby="issue-viewer-description">
          <Dialog.Title className="issue-viewer-dialog-title">{file.filename}</Dialog.Title>
          <Dialog.Description
            id="issue-viewer-description"
            className="issue-viewer-dialog-description"
          >
            Use the page and zoom controls to inspect this attachment.
          </Dialog.Description>
          {expanded && frame(true)}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
