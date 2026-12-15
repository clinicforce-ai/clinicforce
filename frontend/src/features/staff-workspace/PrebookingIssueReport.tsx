import { useRef, useState, type FormEvent } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { ArrowRight, Flag, Paperclip, Trash2, X } from 'lucide-react'
import {
  createPrebookingIssue,
  submitPrebookingIssue,
  uploadPrebookingIssueFile,
  type IssueSubmitResult,
  type IssuePatientContext,
  type IssueVisitContext,
} from '../../services/api/prebooking-issues'
import { issuePagePdf } from './issuePagePdf'

const extensions = [
  '.pdf',
  '.png',
  '.jpg',
  '.jpeg',
  '.gif',
  '.webp',
  '.bmp',
  '.tif',
  '.tiff',
  '.heic',
  '.heif',
  '.xlsx',
  '.xls',
  '.docx',
  '.doc',
]
type SelectedFile = { id: string; file: File; automatic?: boolean }

function displaySize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.ceil(bytes / 1024)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export default function PrebookingIssueReport({
  visit,
  patient,
  triggerLabel = 'Report issue',
  disabled = false,
  onOpenIssues,
}: {
  visit?: IssueVisitContext
  patient?: IssuePatientContext
  triggerLabel?: string
  disabled?: boolean
  onOpenIssues?: () => void
}) {
  const [open, setOpen] = useState(false)
  const [subject, setSubject] = useState('')
  const [description, setDescription] = useState('')
  const [files, setFiles] = useState<SelectedFile[]>([])
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const captureRoot = useRef<HTMLElement | null>(null)
  const [capturing, setCapturing] = useState(false)
  const [captureError, setCaptureError] = useState('')
  const [screenContext, setScreenContext] = useState('')
  const [busy, setBusy] = useState(false)
  const [uploaded, setUploaded] = useState(0)
  const [progressLabel, setProgressLabel] = useState('')
  const [error, setError] = useState('')
  const [reference, setReference] = useState('')
  const [result, setResult] = useState<IssueSubmitResult | null>(null)
  const total = files.reduce((sum, item) => sum + item.file.size, 0)

  function reset() {
    setSubject('')
    setDescription('')
    setFiles([])
    setScreenContext('')
    setCaptureError('')
    setUploaded(0)
    setProgressLabel('')
    setError('')
    setReference('')
    setResult(null)
  }

  function changeOpen(next: boolean) {
    if (busy || capturing) return
    setOpen(next)
    if (!next && result) reset()
  }

  function contextFrom(root: HTMLElement) {
    const alerts = Array.from(root.querySelectorAll<HTMLElement>('[role="alert"], .staff-alert'))
      .filter((element) => element.getClientRects().length > 0)
      .map((element) => element.textContent?.trim())
      .filter((value): value is string => Boolean(value))
    const uniqueAlerts = Array.from(new Set(alerts)).join(' | ').slice(0, 700)
    return `Captured ${new Date().toLocaleString('en-US', { timeZoneName: 'short' })} on ${window.location.pathname}. Rendered ClinicForce alerts: ${uniqueAlerts || 'None shown.'}`
  }

  async function capturePage(root: HTMLElement) {
    setCapturing(true)
    setCaptureError('')
    setScreenContext(contextFrom(root))
    setFiles((current) => current.filter((item) => !item.automatic))
    try {
      const filename = visit || patient ? 'patient-profile.pdf' : 'pre-booking-page.pdf'
      const file = await issuePagePdf(root, filename)
      setFiles((current) => [
        { id: crypto.randomUUID(), file, automatic: true },
        ...current.filter((item) => !item.automatic),
      ])
    } catch {
      setCaptureError(
        'The page PDF could not be captured. Try again; your written report can still be sent.',
      )
    } finally {
      setCapturing(false)
    }
  }

  async function openReport(trigger: HTMLButtonElement) {
    const root = trigger.closest<HTMLElement>('.staff-narrow')
    if (!root) {
      setCaptureError('The ClinicForce page could not be found for capture.')
      setOpen(true)
      return
    }
    captureRoot.current = root
    await capturePage(root)
    setOpen(true)
  }

  function previewPage(file: File) {
    const url = URL.createObjectURL(file)
    window.open(url, '_blank', 'noopener,noreferrer')
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
  }

  function addFiles(selected: FileList | null) {
    if (!selected) return
    const incoming = Array.from(selected)
    const invalid = incoming.find(
      (file) =>
        !extensions.some((extension) => file.name.toLowerCase().endsWith(extension)) || !file.size,
    )
    if (invalid) {
      setError('Choose nonempty PDF, image, Excel or Word files.')
      return
    }
    setError('')
    setFiles((current) => [
      ...current,
      ...incoming.map((file) => ({ id: crypto.randomUUID(), file })),
    ])
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || result) return
    setBusy(true)
    setError('')
    setUploaded(0)
    setProgressLabel('Saving report…')
    try {
      const written = description.trim()
      const suffix = `\n\nClinicForce context at Report issue click: ${screenContext}`
      const details = screenContext ? written + suffix.slice(0, 10000 - written.length) : written
      const issue = await createPrebookingIssue(subject.trim(), details, visit || patient)
      setReference(issue.id)
      let completed = 0
      for (const [index, item] of files.entries()) {
        setProgressLabel(`Uploading file ${index + 1} of ${files.length}: ${item.file.name}`)
        await uploadPrebookingIssueFile(issue.id, item.file, (loaded) =>
          setUploaded(completed + loaded),
        )
        completed += item.file.size
        setUploaded(completed)
      }
      setProgressLabel('Submitting issue…')
      const submitted = await submitPrebookingIssue(issue.id)
      setResult(submitted)
      setProgressLabel('')
    } catch (caught) {
      setError(
        caught instanceof Error
          ? caught.message
          : 'The issue could not be submitted. Please try again.',
      )
      setProgressLabel('')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog.Root open={open} onOpenChange={changeOpen}>
      <button
        ref={triggerRef}
        type="button"
        className="prebooking-issue-trigger"
        disabled={disabled || capturing}
        onClick={(event) => void openReport(event.currentTarget)}
      >
        <Flag size={17} aria-hidden="true" /> {capturing ? 'Capturing page…' : triggerLabel}
      </button>
      <Dialog.Portal>
        <Dialog.Overlay className="prebooking-issue-overlay" />
        <Dialog.Content
          className="prebooking-issue-dialog"
          aria-describedby="prebooking-issue-intro"
          onCloseAutoFocus={(event) => {
            event.preventDefault()
            triggerRef.current?.focus()
          }}
        >
          <div className="prebooking-issue-heading">
            <div>
              <Dialog.Title>
                {visit
                  ? 'Report a visit issue'
                  : patient
                    ? 'Report a patient profile issue'
                    : 'Report a pre-booking issue'}
              </Dialog.Title>
              <Dialog.Description id="prebooking-issue-intro">
                The current view and full page are captured as a PDF. Add a subject, description and
                any other files that help explain the issue.
              </Dialog.Description>
              {visit && (
                <p className="prebooking-issue-context">
                  {visit.patientName} ·{' '}
                  {visit.accountNumber ? `eCW ACCT ${visit.accountNumber} · ` : ''}
                  Visit{' '}
                  {visit.visitAt.includes('T')
                    ? new Date(visit.visitAt).toLocaleString()
                    : `${visit.visitAt} · time unavailable`}
                </p>
              )}
              {patient && !visit && (
                <p className="prebooking-issue-context">
                  {patient.patientName}
                  {patient.accountNumber ? ` · eCW ACCT ${patient.accountNumber}` : ''}
                </p>
              )}
            </div>
            <Dialog.Close
              className="prebooking-issue-close"
              disabled={busy}
              aria-label="Close report issue"
            >
              <X size={20} aria-hidden="true" />
            </Dialog.Close>
          </div>
          {result ? (
            <div className="prebooking-issue-receipt" role="status">
              <strong>Issue submitted</strong>
              <p>Your report is available to the ClinicForce reviewer.</p>
              <p>
                Case ID: <code>{result.id}</code>
              </p>
              <Dialog.Close asChild>
                <button type="button" className="prebooking-issue-done">
                  Done
                </button>
              </Dialog.Close>
              {onOpenIssues && (
                <button
                  type="button"
                  onClick={() => {
                    changeOpen(false)
                    onOpenIssues()
                  }}
                >
                  View my issues <ArrowRight size={17} aria-hidden="true" />
                </button>
              )}
            </div>
          ) : (
            <form onSubmit={(event) => void submit(event)}>
              <label className="prebooking-issue-field">
                <span>
                  Subject <span aria-hidden="true">*</span>
                </span>
                <input
                  value={subject}
                  onChange={(event) => setSubject(event.target.value)}
                  required
                  maxLength={200}
                  disabled={busy}
                  autoFocus
                />
              </label>
              <label className="prebooking-issue-field">
                <span>
                  Description <span aria-hidden="true">*</span>
                </span>
                <textarea
                  value={description}
                  onChange={(event) => setDescription(event.target.value)}
                  required
                  maxLength={10000}
                  rows={5}
                  disabled={busy}
                  placeholder="What did you try, what happened, and what did you expect?"
                />
              </label>
              <div className="prebooking-issue-files">
                <label htmlFor="prebooking-issue-file-input">Files</label>
                <label className="prebooking-issue-add">
                  <Paperclip size={17} aria-hidden="true" /> Add files
                  <input
                    id="prebooking-issue-file-input"
                    type="file"
                    multiple
                    disabled={busy}
                    accept={extensions.join(',')}
                    onChange={(event) => {
                      addFiles(event.target.files)
                      event.target.value = ''
                    }}
                  />
                </label>
                <p>
                  The automatic PDF shows the view at the moment you clicked and the full scrollable
                  page in its current open or closed state. Embedded documents may be omitted. You
                  can remove the PDF or add PDFs, images, Excel and Word files.
                </p>
                {!files.some((item) => item.automatic) && (
                  <button
                    type="button"
                    disabled={busy || capturing}
                    onClick={() => {
                      if (captureRoot.current) void capturePage(captureRoot.current)
                    }}
                  >
                    {capturing ? 'Capturing page…' : 'Capture page PDF again'}
                  </button>
                )}
                {files.length > 0 && (
                  <ul aria-label="Selected files">
                    {files.map((item) => (
                      <li key={item.id}>
                        <span>
                          {item.file.name} <small>({displaySize(item.file.size)})</small>
                          {item.automatic && <small> · Automatically captured</small>}
                        </span>
                        {item.automatic && (
                          <button
                            type="button"
                            className="prebooking-issue-preview"
                            disabled={busy}
                            onClick={() => previewPage(item.file)}
                          >
                            Preview PDF
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={busy}
                          aria-label={`Remove ${item.file.name}`}
                          onClick={() =>
                            setFiles((current) => current.filter((entry) => entry.id !== item.id))
                          }
                        >
                          <Trash2 size={16} aria-hidden="true" />
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              {screenContext && (
                <details className="prebooking-issue-capture-context">
                  <summary>Automatically included screen details</summary>
                  <p>{screenContext}</p>
                </details>
              )}
              {captureError && (
                <p className="prebooking-issue-error" role="alert">
                  {captureError}
                </p>
              )}
              {progressLabel && (
                <div className="prebooking-issue-progress" role="status">
                  <span>{progressLabel}</span>
                  {total > 0 && <progress max={total} value={uploaded} />}
                </div>
              )}
              {error && (
                <p className="prebooking-issue-error" role="alert">
                  {error}
                  {reference && ` Reference: ${reference}`}
                </p>
              )}
              <div className="prebooking-issue-actions">
                {onOpenIssues && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => {
                      changeOpen(false)
                      onOpenIssues()
                    }}
                  >
                    View my issues <ArrowRight size={17} aria-hidden="true" />
                  </button>
                )}
                <Dialog.Close asChild>
                  <button type="button" disabled={busy}>
                    Cancel
                  </button>
                </Dialog.Close>
                <button type="submit" disabled={busy} className="prebooking-issue-send">
                  {busy ? 'Submitting…' : 'Submit issue'}
                </button>
              </div>
            </form>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
