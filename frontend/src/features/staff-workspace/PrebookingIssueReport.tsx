import { useState, type FormEvent } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { ArrowRight, Flag, Paperclip, Trash2, X } from 'lucide-react'
import {
  createPrebookingIssue,
  submitPrebookingIssue,
  uploadPrebookingIssueFile,
  type IssueSubmitResult,
  type IssueVisitContext,
} from '../../services/api/prebooking-issues'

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
type SelectedFile = { id: string; file: File }

function displaySize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.ceil(bytes / 1024)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export default function PrebookingIssueReport({
  visit,
  onOpenIssues,
}: {
  visit?: IssueVisitContext
  onOpenIssues?: () => void
}) {
  const [open, setOpen] = useState(false)
  const [subject, setSubject] = useState('')
  const [description, setDescription] = useState('')
  const [files, setFiles] = useState<SelectedFile[]>([])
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
    setUploaded(0)
    setProgressLabel('')
    setError('')
    setReference('')
    setResult(null)
  }

  function changeOpen(next: boolean) {
    if (busy) return
    setOpen(next)
    if (!next && result) reset()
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
      const issue = await createPrebookingIssue(subject.trim(), description.trim(), visit)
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
      <Dialog.Trigger asChild>
        <button type="button" className="prebooking-issue-trigger">
          <Flag size={17} aria-hidden="true" /> Report issue
        </button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="prebooking-issue-overlay" />
        <Dialog.Content
          className="prebooking-issue-dialog"
          aria-describedby="prebooking-issue-intro"
        >
          <div className="prebooking-issue-heading">
            <div>
              <Dialog.Title>
                {visit ? 'Report a visit issue' : 'Report a pre-booking issue'}
              </Dialog.Title>
              <Dialog.Description id="prebooking-issue-intro">
                Tell us what happened. Add screenshots or documents if they help explain the issue.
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
                <label htmlFor="prebooking-issue-file-input">Files (optional)</label>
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
                  PDFs, images, Excel and Word documents. Documents can have any number of pages.
                  Files are stored securely for the ClinicForce reviewer.
                </p>
                {files.length > 0 && (
                  <ul aria-label="Selected files">
                    {files.map((item) => (
                      <li key={item.id}>
                        <span>
                          {item.file.name} <small>({displaySize(item.file.size)})</small>
                        </span>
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
