import { lazy, Suspense, useEffect, useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import {
  ArrowLeft,
  CheckCircle2,
  Eye,
  FileDown,
  FileText,
  RefreshCw,
  RotateCcw,
  Trash2,
} from 'lucide-react'
import {
  changeIssueStatus,
  deleteIssue,
  getClinicIssues,
  getIssueClinics,
  getIssueDetail,
  issueFileDownloadUrl,
  type IssueClinic,
  type IssueDetail,
  type IssueSummary,
} from '../../services/api/prebooking-issues'
import IssueConversation from './IssueConversation'

const IssueAttachmentViewer = lazy(() => import('./IssueAttachmentViewer'))

function dateLabel(value: string) {
  return value.includes('T') ? new Date(value).toLocaleString() : `${value} · time unavailable`
}

function sizeLabel(bytes: number) {
  return bytes < 1024 * 1024
    ? `${Math.ceil(bytes / 1024)} KB`
    : `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export default function DeveloperIssueInbox() {
  const [clinics, setClinics] = useState<IssueClinic[]>([])
  const [clinicId, setClinicId] = useState('')
  const [issues, setIssues] = useState<IssueSummary[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [selectedId, setSelectedId] = useState('')
  const [detail, setDetail] = useState<IssueDetail | null>(null)
  const [filePage, setFilePage] = useState(1)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const [previewId, setPreviewId] = useState('')
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    const refresh = () => {
      if (!saving && document.visibilityState === 'visible') setRevision((value) => value + 1)
    }
    window.addEventListener('focus', refresh)
    const timer = window.setInterval(refresh, 30_000)
    return () => {
      window.removeEventListener('focus', refresh)
      window.clearInterval(timer)
    }
  }, [saving])

  async function updateStatus(status: 'submitted' | 'resolved') {
    if (!detail) return
    setSaving(true)
    setError('')
    try {
      await changeIssueStatus(detail.id, status)
      setRevision((value) => value + 1)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Unable to update this case.')
    } finally {
      setSaving(false)
    }
  }

  async function removeIssue() {
    if (!detail) return
    setSaving(true)
    setError('')
    try {
      await deleteIssue(detail.id)
      setConfirmDelete(false)
      setSelectedId('')
      setDetail(null)
      setPreviewId('')
      setRevision((value) => value + 1)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Unable to delete this case.')
      setConfirmDelete(false)
      setDetail((current) => (current ? { ...current, status: 'deleting' } : current))
    } finally {
      setSaving(false)
    }
  }

  useEffect(() => {
    let active = true
    getIssueClinics()
      .then((items) => {
        if (active) {
          setClinics(items)
          setClinicId((current) => current || items[0]?.practice_id || '')
        }
      })
      .catch((caught) => {
        if (active) setError(caught instanceof Error ? caught.message : 'Unable to load clinics.')
      })
    return () => {
      active = false
    }
  }, [revision])

  useEffect(() => {
    if (!clinicId) return
    let active = true
    queueMicrotask(() => {
      if (active) setBusy(true)
    })
    getClinicIssues(clinicId, page)
      .then((result) => {
        if (active) {
          setIssues(result.issues)
          setTotal(result.total)
          setError('')
        }
      })
      .catch((caught) => {
        if (active) setError(caught instanceof Error ? caught.message : 'Unable to load issues.')
      })
      .finally(() => {
        if (active) setBusy(false)
      })
    return () => {
      active = false
    }
  }, [clinicId, page, revision])

  useEffect(() => {
    if (!selectedId) return
    let active = true
    getIssueDetail(selectedId, filePage)
      .then((item) => {
        if (active) {
          setDetail(item)
          setError('')
        }
      })
      .catch((caught) => {
        if (active) setError(caught instanceof Error ? caught.message : 'Unable to load the case.')
      })
    return () => {
      active = false
    }
  }, [selectedId, filePage, revision])

  const clinic = clinics.find((item) => item.practice_id === clinicId)
  return (
    <div className="developer-issues">
      <header className="developer-issues-header">
        <div>
          <p className="staff-eyebrow">ClinicForce · Issue review</p>
          <h1>{detail ? 'Issue details' : 'Reported issues'}</h1>
          <p className="staff-muted">
            Review, resolve and manage staff reports, visit context and files.
          </p>
        </div>
        <button
          type="button"
          className="staff-text-button"
          onClick={() => setRevision((value) => value + 1)}
          aria-label="Refresh reports"
        >
          <RefreshCw size={17} /> Refresh
        </button>
      </header>
      {error && (
        <p role="alert" className="staff-error">
          {error}
        </p>
      )}
      {detail ? (
        <article className="developer-issue-detail">
          <button
            type="button"
            className="staff-text-button"
            disabled={saving}
            onClick={() => {
              setSelectedId('')
              setDetail(null)
              setFilePage(1)
              setPreviewId('')
            }}
          >
            <ArrowLeft size={17} /> Back to {clinic?.practice_name || 'issues'}
          </button>
          <p className="staff-eyebrow">{clinic?.practice_name || detail.practice_id}</p>
          <h2>{detail.subject}</h2>
          <div className="developer-issue-actions">
            <span className={`developer-issue-status is-${detail.status}`}>
              {detail.status === 'resolved'
                ? 'Resolved'
                : detail.status === 'deleting'
                  ? 'Deletion pending'
                  : 'Pending'}
            </span>
            {detail.status !== 'deleting' && (
              <button
                type="button"
                className="staff-text-button"
                disabled={saving}
                onClick={() =>
                  void updateStatus(detail.status === 'resolved' ? 'submitted' : 'resolved')
                }
              >
                {detail.status === 'resolved' ? (
                  <RotateCcw size={17} />
                ) : (
                  <CheckCircle2 size={17} />
                )}
                {detail.status === 'resolved' ? 'Reopen case' : 'Mark resolved'}
              </button>
            )}
            <button
              type="button"
              className="developer-issue-delete"
              disabled={saving}
              onClick={() => setConfirmDelete(true)}
            >
              <Trash2 size={17} />{' '}
              {detail.status === 'deleting' ? 'Retry deletion' : 'Delete issue'}
            </button>
          </div>
          {detail.resolved_at && (
            <p className="staff-muted">Closed {dateLabel(detail.resolved_at)}</p>
          )}
          <dl className="developer-issue-meta">
            <div>
              <dt>Case ID</dt>
              <dd>
                <code>{detail.id}</code>
              </dd>
            </div>
            <div>
              <dt>Submitted</dt>
              <dd>{dateLabel(detail.submitted_at)}</dd>
            </div>
            <div>
              <dt>Reported by</dt>
              <dd>
                {detail.reporter_name} · {detail.reporter_login}
              </dd>
            </div>
            {detail.patient_name && (
              <div>
                <dt>Patient</dt>
                <dd>{detail.patient_name}</dd>
              </div>
            )}
            {detail.account_number && (
              <div>
                <dt>eCW account</dt>
                <dd>{detail.account_number}</dd>
              </div>
            )}
            {detail.visit_at && (
              <div>
                <dt>Visit date and time</dt>
                <dd>{dateLabel(detail.visit_at)}</dd>
              </div>
            )}
          </dl>
          <h3>Original report</h3>
          <p className="developer-issue-description">{detail.description}</p>
          <h3>Attached files ({detail.file_count})</h3>
          {detail.files.length ? (
            <ul className="developer-issue-files">
              {detail.files.map((file) => (
                <li key={file.id}>
                  <div className="developer-issue-file-row">
                    <div className="developer-issue-file-title">
                      <FileText size={20} aria-hidden="true" />
                      <div>
                        <span className="developer-issue-file-name">{file.filename}</span>
                        <small>{sizeLabel(file.size_bytes)}</small>
                      </div>
                    </div>
                    <div className="developer-issue-file-actions">
                      <button
                        type="button"
                        aria-expanded={previewId === file.id}
                        aria-controls={`issue-preview-${file.id}`}
                        onClick={() =>
                          setPreviewId((current) => (current === file.id ? '' : file.id))
                        }
                      >
                        <Eye size={17} /> {previewId === file.id ? 'Hide preview' : 'View file'}
                      </button>
                      <a href={issueFileDownloadUrl(detail.id, file.id)}>
                        <FileDown size={17} /> Download
                      </a>
                    </div>
                  </div>
                  {previewId === file.id && (
                    <div className="developer-issue-preview" id={`issue-preview-${file.id}`}>
                      <Suspense fallback={<p role="status">Opening viewer…</p>}>
                        <IssueAttachmentViewer
                          issueId={detail.id}
                          file={file}
                          onClose={() => setPreviewId('')}
                        />
                      </Suspense>
                    </div>
                  )}
                </li>
              ))}
            </ul>
          ) : (
            <p className="staff-muted">No files attached.</p>
          )}
          {detail.file_count > 100 && (
            <div className="developer-issues-pages">
              <button
                type="button"
                disabled={filePage === 1}
                onClick={() => setFilePage((value) => value - 1)}
              >
                Previous files
              </button>
              <span>Page {filePage}</span>
              <button
                type="button"
                disabled={filePage * 100 >= detail.file_count}
                onClick={() => setFilePage((value) => value + 1)}
              >
                Next files
              </button>
            </div>
          )}
          <IssueConversation
            key={detail.id}
            detail={detail}
            saving={saving}
            onSaving={setSaving}
            onPosted={() => setRevision((value) => value + 1)}
          />
        </article>
      ) : (
        <>
          <label className="staff-field developer-clinic-select">
            <span>Clinic</span>
            <select
              value={clinicId}
              onChange={(event) => {
                if (event.target.value === clinicId) return
                setClinicId(event.target.value)
                setPage(1)
                setIssues([])
              }}
            >
              {clinics.map((item) => (
                <option key={item.practice_id} value={item.practice_id}>
                  {item.practice_name} ({item.issue_count})
                </option>
              ))}
            </select>
          </label>
          {busy && (
            <p role="status" className="staff-muted">
              Loading issues…
            </p>
          )}
          {!busy && !issues.length && (
            <p className="staff-muted">
              {clinics.length
                ? 'No submitted issues for this clinic.'
                : 'No clinics to review yet.'}
            </p>
          )}
          <div className="developer-issue-list">
            {issues.map((issue) => (
              <button
                type="button"
                key={issue.id}
                onClick={() => {
                  setDetail(null)
                  setSelectedId(issue.id)
                  setFilePage(1)
                  setPreviewId('')
                }}
              >
                <span className="developer-issue-list-title">{issue.subject}</span>
                <span className={`developer-issue-status is-${issue.status}`}>
                  {issue.status === 'resolved'
                    ? 'Resolved'
                    : issue.status === 'deleting'
                      ? 'Deletion pending'
                      : 'Pending'}
                </span>
                <span className="staff-muted">{issue.description}</span>
                <small>
                  Case {issue.id} · {issue.reporter_name} · {dateLabel(issue.submitted_at)}
                  {issue.patient_name && ` · ${issue.patient_name}`}
                </small>
              </button>
            ))}
          </div>
          {total > 50 && (
            <div className="developer-issues-pages">
              <button
                type="button"
                disabled={page === 1 || busy}
                onClick={() => setPage((value) => value - 1)}
              >
                Previous
              </button>
              <span>
                Page {page} of {Math.ceil(total / 50)}
              </span>
              <button
                type="button"
                disabled={page * 50 >= total || busy}
                onClick={() => setPage((value) => value + 1)}
              >
                Next
              </button>
            </div>
          )}
        </>
      )}
      <Dialog.Root open={confirmDelete && !!detail} onOpenChange={setConfirmDelete}>
        <Dialog.Portal>
          <Dialog.Overlay className="developer-issue-modal-backdrop" />
          <Dialog.Content
            className="developer-issue-modal"
            onEscapeKeyDown={(event) => saving && event.preventDefault()}
          >
            <Dialog.Title>Delete this issue?</Dialog.Title>
            <Dialog.Description>
              This permanently deletes case {detail?.id} and all its attached files. This cannot be
              undone.
            </Dialog.Description>
            <div className="developer-issue-modal-actions">
              <Dialog.Close asChild>
                <button type="button" disabled={saving}>
                  Cancel
                </button>
              </Dialog.Close>
              <button
                type="button"
                className="developer-issue-delete"
                onClick={() => void removeIssue()}
                disabled={saving}
              >
                <Trash2 size={17} /> {saving ? 'Deleting…' : 'Delete issue and files'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </div>
  )
}
