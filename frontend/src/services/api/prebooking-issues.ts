import { json, request } from './client'

const base = '/api/staff/prebooking-issues'

export const issueFileExtensions = [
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

export type IssueSubmitResult = {
  id: string
  status: 'submitted'
  message?: string
}

export type IssueClinic = { practice_id: string; practice_name: string; issue_count: number }
export type IssueSummary = {
  id: string
  subject: string
  description: string
  created_at: string
  submitted_at: string
  reporter_name: string
  reporter_login: string
  status: 'submitted' | 'resolved' | 'deleting'
  resolved_at: string | null
  patient_name: string | null
  account_number: string | null
  visit_at: string | null
}
export type IssueFile = { id: string; filename: string; content_type: string; size_bytes: number }
export type IssueUpdate = {
  id: string
  body: string
  created_at: string
  author_name: string
  author_role?: 'staff' | 'developer'
  files?: IssueFile[]
}
export type IssueDetail = IssueSummary & {
  practice_id: string
  file_count: number
  page: number
  files: IssueFile[]
  updates: IssueUpdate[]
}

export type IssuePatientContext = {
  patientId: string
  patientName: string
  accountNumber: string | null
}
export type IssueVisitContext = IssuePatientContext & {
  appointmentId: string
  visitAt: string
}

export function getMyIssues(page: number) {
  return request<{ total: number; page: number; issues: IssueSummary[] }>(
    `${base}/mine?page=${page}`,
  )
}

export function addIssueUpdate(
  issueId: string,
  body: string,
  fileIds: string[] = [],
  commentId?: string,
) {
  return request<IssueUpdate>(
    `${base}/${encodeURIComponent(issueId)}/updates`,
    json({ body, file_ids: fileIds, comment_id: commentId }),
  )
}

export function getIssueClinics() {
  return request<IssueClinic[]>(`${base}/clinics`)
}

export function getClinicIssues(practiceId: string, page: number) {
  return request<{ total: number; page: number; issues: IssueSummary[] }>(
    `${base}?practice_id=${encodeURIComponent(practiceId)}&page=${page}`,
  )
}

export function getIssueDetail(issueId: string, page: number) {
  return request<IssueDetail>(`${base}/${encodeURIComponent(issueId)}?page=${page}`)
}

export function issueFileDownloadUrl(issueId: string, fileId: string) {
  return `${base}/${encodeURIComponent(issueId)}/files/${encodeURIComponent(fileId)}/download`
}

export function issueFilePreviewUrl(issueId: string, fileId: string) {
  return `${base}/${encodeURIComponent(issueId)}/files/${encodeURIComponent(fileId)}/preview`
}

export function changeIssueStatus(issueId: string, status: 'submitted' | 'resolved') {
  return request(`${base}/${encodeURIComponent(issueId)}/status`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status }),
  })
}

export function deleteIssue(issueId: string) {
  return request(
    `${base}/${encodeURIComponent(issueId)}`,
    { method: 'DELETE' },
    { timeoutMs: 120_000 },
  )
}

export function createPrebookingIssue(
  subject: string,
  description: string,
  context?: IssuePatientContext | IssueVisitContext,
) {
  return request<{ id: string; status: 'draft' }>(
    base,
    json({
      subject,
      description,
      ...(context ? { patient_id: context.patientId } : {}),
      ...(context && 'appointmentId' in context ? { appointment_id: context.appointmentId } : {}),
    }),
  )
}

function sendPart(url: string, part: Blob, onProgress: (loaded: number) => void) {
  return new Promise<string>((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('PUT', url)
    xhr.upload.onprogress = (event) => onProgress(event.loaded)
    xhr.onerror = () => reject(new Error('The file upload was interrupted. Try again.'))
    xhr.onabort = () => reject(new Error('The file upload was canceled.'))
    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status >= 300) {
        reject(new Error('The file storage service rejected an upload part. Try again.'))
        return
      }
      const etag = xhr.getResponseHeader('ETag')
      if (!etag) {
        reject(new Error('The file upload could not be verified. Try again.'))
        return
      }
      resolve(etag)
    }
    xhr.send(part)
  })
}

export async function uploadPrebookingIssueFile(
  issueId: string,
  file: File,
  onProgress: (loaded: number) => void,
  forUpdate = false,
) {
  const prefix = `${base}/${encodeURIComponent(issueId)}/files`
  const started = await request<{ id: string; part_size: number; part_count: number }>(
    prefix,
    json({
      filename: file.name,
      size_bytes: file.size,
      ...(forUpdate ? { for_update: true } : {}),
    }),
  )
  const parts: Array<{ part_number: number; etag: string }> = []
  for (let number = 1; number <= started.part_count; number += 1) {
    const offset = (number - 1) * started.part_size
    const chunk = file.slice(offset, Math.min(offset + started.part_size, file.size))
    const signed = await request<{ url: string }>(
      `${prefix}/${encodeURIComponent(started.id)}/parts/${number}`,
      json({}),
    )
    const etag = await sendPart(signed.url, chunk, (loaded) => onProgress(offset + loaded))
    parts.push({ part_number: number, etag })
    onProgress(Math.min(offset + chunk.size, file.size))
  }
  await request(`${prefix}/${encodeURIComponent(started.id)}/complete`, json({ parts }), {
    timeoutMs: 120_000,
  })
  return started.id
}

export function submitPrebookingIssue(issueId: string) {
  return request<IssueSubmitResult>(`${base}/${encodeURIComponent(issueId)}/submit`, json({}), {
    timeoutMs: 120_000,
  })
}
