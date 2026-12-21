import { lazy, Suspense, useState, type FormEvent } from 'react'
import { Eye, FileDown, Paperclip, Send, X } from 'lucide-react'
import {
  addIssueUpdate,
  issueFileDownloadUrl,
  issueFileExtensions,
  uploadPrebookingIssueFile,
  type IssueDetail,
} from '../../services/api/prebooking-issues'

const IssueAttachmentViewer = lazy(() => import('./IssueAttachmentViewer'))
type Attachment = { key: string; file: File; uploadedId?: string }

export default function IssueConversation({
  detail,
  saving,
  onSaving,
  onPosted,
}: {
  detail: IssueDetail
  saving: boolean
  onSaving: (saving: boolean) => void
  onPosted: () => void
}) {
  const [body, setBody] = useState('')
  const [attachments, setAttachments] = useState<Attachment[]>([])
  const [error, setError] = useState('')
  const [progress, setProgress] = useState('')
  const [previewId, setPreviewId] = useState('')
  const [commentId, setCommentId] = useState(() => crypto.randomUUID())

  function selectFiles(files: FileList | null) {
    if (!files) return
    const selected = Array.from(files)
    if (
      selected.some(
        (file) =>
          !file.size || !issueFileExtensions.some((ext) => file.name.toLowerCase().endsWith(ext)),
      )
    ) {
      setError('Choose non-empty PDF, image, Excel or Word files.')
      return
    }
    setError('')
    setCommentId(crypto.randomUUID())
    setAttachments((current) => [
      ...current,
      ...selected.map((file) => ({ key: crypto.randomUUID(), file })),
    ])
  }

  async function post(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (saving || (!body.trim() && !attachments.length)) return
    onSaving(true)
    setError('')
    try {
      const fileIds: string[] = []
      for (const attachment of attachments) {
        let id = attachment.uploadedId
        if (!id) {
          setProgress(`Uploading ${attachment.file.name}…`)
          id = await uploadPrebookingIssueFile(
            detail.id,
            attachment.file,
            (loaded) => {
              setProgress(
                `Uploading ${attachment.file.name} · ${Math.round((loaded / attachment.file.size) * 100)}%`,
              )
            },
            true,
          )
          setAttachments((current) =>
            current.map((item) =>
              item.key === attachment.key ? { ...item, uploadedId: id } : item,
            ),
          )
        }
        fileIds.push(id)
      }
      setProgress('Posting comment…')
      await addIssueUpdate(detail.id, body.trim(), fileIds, commentId)
      setBody('')
      setAttachments([])
      setCommentId(crypto.randomUUID())
      onPosted()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Unable to post the comment.')
    } finally {
      setProgress('')
      onSaving(false)
    }
  }

  return (
    <section aria-label="Issue conversation" className="issue-conversation">
      <h3>Conversation</h3>
      {!detail.updates?.length && <p className="staff-muted">No comments yet.</p>}
      {detail.updates?.map((item) => (
        <article
          className={`staff-issue-update ${item.author_role === 'developer' ? 'is-reviewer' : ''}`}
          key={item.id}
        >
          <strong>
            {item.author_name} ·{' '}
            {item.author_role === 'developer' ? 'ClinicForce reviewer' : 'Clinic team'}
          </strong>
          <small>{new Date(item.created_at).toLocaleString()}</small>
          {item.body && <p>{item.body}</p>}
          {!!item.files?.length && (
            <ul className="staff-issue-files">
              {item.files.map((file) => (
                <li key={file.id}>
                  <span>{file.filename}</span>
                  <div className="developer-issue-file-actions">
                    <button
                      type="button"
                      aria-expanded={previewId === file.id}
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
                  {previewId === file.id && (
                    <div className="developer-issue-preview issue-comment-preview">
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
          )}
        </article>
      ))}
      {detail.status === 'submitted' && (
        <form className="staff-issue-update-form" onSubmit={(event) => void post(event)}>
          <label htmlFor="issue-comment">Write a comment</label>
          <textarea
            id="issue-comment"
            rows={4}
            maxLength={10000}
            value={body}
            onChange={(event) => {
              setBody(event.target.value)
              setCommentId(crypto.randomUUID())
            }}
            disabled={saving}
            placeholder="Reply to this issue…"
          />
          <label className="issue-comment-attachments">
            <Paperclip size={17} /> Attach files
            <input
              type="file"
              multiple
              accept={issueFileExtensions.join(',')}
              disabled={saving}
              onChange={(event) => {
                selectFiles(event.target.files)
                event.target.value = ''
              }}
            />
          </label>
          {attachments.length > 0 && (
            <ul className="staff-issue-files">
              {attachments.map((item) => (
                <li key={item.key}>
                  <span>
                    {item.file.name}
                    {item.uploadedId ? ' · Uploaded' : ''}
                  </span>
                  <button
                    type="button"
                    className="staff-text-button"
                    aria-label={`Remove ${item.file.name}`}
                    disabled={saving}
                    onClick={() => {
                      setAttachments((current) => current.filter((file) => file.key !== item.key))
                      setCommentId(crypto.randomUUID())
                    }}
                  >
                    <X size={17} /> Remove
                  </button>
                </li>
              ))}
            </ul>
          )}
          {error && (
            <p role="alert" className="staff-error">
              {error}
            </p>
          )}
          {progress && (
            <p role="status" className="staff-muted">
              {progress}
            </p>
          )}
          <button
            type="submit"
            disabled={saving || (!body.trim() && !attachments.length)}
            className="staff-primary"
          >
            <Send size={17} /> Post comment
          </button>
        </form>
      )}
      {detail.status === 'resolved' && (
        <p className="staff-muted">Reopen this issue to post a comment.</p>
      )}
    </section>
  )
}
