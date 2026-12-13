import { useEffect, useState } from 'react'
import { ArrowLeft, FileDown, RefreshCw } from 'lucide-react'
import {
  getClinicIssues,
  getIssueClinics,
  getIssueDetail,
  issueFileDownloadUrl,
  type IssueClinic,
  type IssueDetail,
  type IssueSummary,
} from '../../services/api/prebooking-issues'

function dateLabel(value: string) {
  return new Date(value).toLocaleString()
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
          <p className="staff-muted">Review submitted pre-booking reports and their files.</p>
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
            onClick={() => {
              setSelectedId('')
              setDetail(null)
              setFilePage(1)
            }}
          >
            <ArrowLeft size={17} /> Back to {clinic?.practice_name || 'issues'}
          </button>
          <p className="staff-eyebrow">{clinic?.practice_name || detail.practice_id}</p>
          <h2>{detail.subject}</h2>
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
          </dl>
          <h3>Description</h3>
          <p className="developer-issue-description">{detail.description}</p>
          <h3>Attached files ({detail.file_count})</h3>
          {detail.files.length ? (
            <ul className="developer-issue-files">
              {detail.files.map((file) => (
                <li key={file.id}>
                  <span>
                    {file.filename} <small>({sizeLabel(file.size_bytes)})</small>
                  </span>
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
                }}
              >
                <span className="developer-issue-list-title">{issue.subject}</span>
                <span className="staff-muted">{issue.description}</span>
                <small>
                  Case {issue.id} · {issue.reporter_name} · {dateLabel(issue.submitted_at)}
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
    </div>
  )
}
