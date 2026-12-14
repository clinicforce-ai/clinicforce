import { useEffect, useState, type FormEvent } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { ArrowLeft, CheckCircle2, FileDown, RefreshCw, RotateCcw, Trash2 } from 'lucide-react'
import {
  addIssueUpdate,
  changeIssueStatus,
  deleteIssue,
  getIssueDetail,
  getMyIssues,
  issueFileDownloadUrl,
  type IssueDetail,
  type IssueSummary,
} from '../../services/api/prebooking-issues'

const dateLabel = (value: string) =>
  value.includes('T') ? new Date(value).toLocaleString() : `${value} · time unavailable`
const statusLabel = (status: IssueSummary['status']) =>
  status === 'resolved' ? 'Resolved' : status === 'deleting' ? 'Deletion pending' : 'Pending'

export default function StaffIssueHistory({ onBack }: { onBack: () => void }) {
  const [page, setPage] = useState(1)
  const [issues, setIssues] = useState<IssueSummary[]>([])
  const [total, setTotal] = useState(0)
  const [selectedId, setSelectedId] = useState('')
  const [detail, setDetail] = useState<IssueDetail | null>(null)
  const [filePage, setFilePage] = useState(1)
  const [revision, setRevision] = useState(0)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [update, setUpdate] = useState('')
  const [confirmDelete, setConfirmDelete] = useState(false)

  useEffect(() => {
    const refresh = () => setRevision((value) => value + 1)
    window.addEventListener('focus', refresh)
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible' && !saving) refresh()
    }, 30_000)
    return () => {
      window.removeEventListener('focus', refresh)
      window.clearInterval(timer)
    }
  }, [saving])

  useEffect(() => {
    let active = true
    getMyIssues(page)
      .then((result) => {
        if (active) {
          setIssues(result.issues)
          setTotal(result.total)
          setError('')
        }
      })
      .catch((caught) => {
        if (active)
          setError(caught instanceof Error ? caught.message : 'Unable to load your issues.')
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [page, revision])

  useEffect(() => {
    if (!selectedId) return
    let active = true
    getIssueDetail(selectedId, filePage)
      .then((item) => {
        if (active) setDetail(item)
      })
      .catch((caught) => {
        if (active) {
          setError(caught instanceof Error ? caught.message : 'This issue is no longer available.')
          setSelectedId('')
          setDetail(null)
          setRevision((value) => value + 1)
        }
      })
    return () => {
      active = false
    }
  }, [selectedId, filePage, revision])

  async function setStatus() {
    if (!detail) return
    setSaving(true)
    setError('')
    try {
      await changeIssueStatus(detail.id, detail.status === 'resolved' ? 'submitted' : 'resolved')
      setRevision((value) => value + 1)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Unable to change status.')
    } finally {
      setSaving(false)
    }
  }

  async function saveUpdate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!detail || !update.trim()) return
    setSaving(true)
    setError('')
    try {
      await addIssueUpdate(detail.id, update.trim())
      setUpdate('')
      setRevision((value) => value + 1)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Unable to add information.')
    } finally {
      setSaving(false)
    }
  }

  async function remove() {
    if (!detail) return
    setSaving(true)
    setError('')
    try {
      await deleteIssue(detail.id)
      setConfirmDelete(false)
      setSelectedId('')
      setDetail(null)
      setRevision((value) => value + 1)
    } catch (caught) {
      setConfirmDelete(false)
      setError(
        caught instanceof Error ? caught.message : 'Unable to delete this issue. Retry deletion.',
      )
      setRevision((value) => value + 1)
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="developer-issues staff-issue-history">
      <button
        type="button"
        className="staff-text-button"
        onClick={() => {
          if (detail) {
            setDetail(null)
            setSelectedId('')
            setFilePage(1)
          } else onBack()
        }}
      >
        <ArrowLeft size={17} /> {detail ? 'Back to my issues' : 'Back to clinical patients'}
      </button>
      <header className="developer-issues-header">
        <div>
          <p className="staff-eyebrow">ClinicForce · Reports</p>
          <h1>{detail ? 'Issue details' : 'My reported issues'}</h1>
          <p className="staff-muted">Your reports and their current review status.</p>
        </div>
        <button
          type="button"
          className="staff-text-button"
          onClick={() => {
            setLoading(true)
            setRevision((value) => value + 1)
          }}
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
          <h2>{detail.subject}</h2>
          <div className="developer-issue-actions">
            <span className={`developer-issue-status is-${detail.status}`}>
              {statusLabel(detail.status)}
            </span>
            {detail.status !== 'deleting' && (
              <button
                type="button"
                className="staff-text-button"
                disabled={saving}
                onClick={() => void setStatus()}
              >
                {detail.status === 'resolved' ? (
                  <RotateCcw size={17} />
                ) : (
                  <CheckCircle2 size={17} />
                )}
                {detail.status === 'resolved' ? 'Change to pending' : 'Mark resolved'}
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
              <dd>{detail.reporter_name}</dd>
            </div>
            {detail.account_number && (
              <div>
                <dt>eCW account</dt>
                <dd>{detail.account_number}</dd>
              </div>
            )}
            {detail.patient_name && (
              <div>
                <dt>Patient</dt>
                <dd>{detail.patient_name}</dd>
              </div>
            )}
            {detail.visit_at && (
              <div>
                <dt>Visit</dt>
                <dd>{dateLabel(detail.visit_at)}</dd>
              </div>
            )}
            {detail.resolved_at && (
              <div>
                <dt>Resolved</dt>
                <dd>{dateLabel(detail.resolved_at)}</dd>
              </div>
            )}
          </dl>
          <h3>Original report</h3>
          <p className="developer-issue-description">{detail.description}</p>
          {detail.updates?.length > 0 && (
            <section aria-label="Additional information">
              <h3>Additional information</h3>
              {detail.updates.map((item) => (
                <article className="staff-issue-update" key={item.id}>
                  <strong>New information · {item.author_name}</strong>
                  <small>{dateLabel(item.created_at)}</small>
                  <p>{item.body}</p>
                </article>
              ))}
            </section>
          )}
          {detail.status === 'submitted' && (
            <form className="staff-issue-update-form" onSubmit={(event) => void saveUpdate(event)}>
              <label htmlFor="staff-issue-update">Add information</label>
              <textarea
                id="staff-issue-update"
                required
                maxLength={10000}
                rows={4}
                value={update}
                onChange={(event) => setUpdate(event.target.value)}
                disabled={saving}
                placeholder="What else should the reviewer know?"
              />
              <button type="submit" disabled={saving || !update.trim()} className="staff-primary">
                {saving ? 'Saving…' : 'Add information'}
              </button>
            </form>
          )}
          {detail.status === 'resolved' && (
            <p className="staff-muted">Change to pending to add more information.</p>
          )}
          <h3>Attached files ({detail.file_count})</h3>
          {detail.files.length ? (
            <ul className="staff-issue-files">
              {detail.files.map((file) => (
                <li key={file.id}>
                  <span>{file.filename}</span>
                  <a href={issueFileDownloadUrl(detail.id, file.id)}>
                    <FileDown size={17} /> Download
                  </a>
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
                onClick={() => setFilePage(filePage - 1)}
              >
                Previous files
              </button>
              <span>Page {filePage}</span>
              <button
                type="button"
                disabled={filePage * 100 >= detail.file_count}
                onClick={() => setFilePage(filePage + 1)}
              >
                Next files
              </button>
            </div>
          )}
        </article>
      ) : (
        <>
          {loading && (
            <p role="status" className="staff-muted">
              Loading issues…
            </p>
          )}
          {!loading && !issues.length && (
            <p className="staff-muted">You have not submitted any issues yet.</p>
          )}
          <div className="developer-issue-list">
            {issues.map((issue) => (
              <button
                type="button"
                key={issue.id}
                onClick={() => {
                  setSelectedId(issue.id)
                  setFilePage(1)
                }}
              >
                <span className="developer-issue-list-title">{issue.subject}</span>
                <span className={`developer-issue-status is-${issue.status}`}>
                  {statusLabel(issue.status)}
                </span>
                <span className="staff-muted">{issue.description}</span>
                <small>
                  {issue.patient_name ? `${issue.patient_name} · ` : ''}Submitted{' '}
                  {dateLabel(issue.submitted_at)} · Case {issue.id}
                </small>
              </button>
            ))}
          </div>
          {total > 50 && (
            <div className="developer-issues-pages">
              <button
                type="button"
                disabled={page === 1 || loading}
                onClick={() => {
                  setLoading(true)
                  setPage(page - 1)
                }}
              >
                Previous
              </button>
              <span>
                Page {page} of {Math.ceil(total / 50)}
              </span>
              <button
                type="button"
                disabled={page * 50 >= total || loading}
                onClick={() => {
                  setLoading(true)
                  setPage(page + 1)
                }}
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
              This permanently removes the report from your list and the ClinicForce reviewer inbox,
              including its files and updates.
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
                disabled={saving}
                onClick={() => void remove()}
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
