import { json, request } from './client'

const base = '/api/staff/prebooking-issues'

export type IssueSubmitResult = {
  id: string
  status: 'sent' | 'email_unconfirmed' | 'sending'
  message?: string
}

export function createPrebookingIssue(subject: string, description: string) {
  return request<{ id: string; status: 'draft' }>(base, json({ subject, description }))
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
) {
  const prefix = `${base}/${encodeURIComponent(issueId)}/files`
  const started = await request<{ id: string; part_size: number; part_count: number }>(
    prefix,
    json({ filename: file.name, size_bytes: file.size }),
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
}

export function submitPrebookingIssue(issueId: string) {
  return request<IssueSubmitResult>(`${base}/${encodeURIComponent(issueId)}/submit`, json({}), {
    timeoutMs: 120_000,
  })
}
