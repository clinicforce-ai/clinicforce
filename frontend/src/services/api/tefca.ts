import { json, request } from './client'

export interface TefcaStatus {
  available: boolean
  consented: boolean
  current_notice_version: string
  notice_version: string | null
  notice_url: string | null
  granted_at: string | null
  events: { event: string; created_at: string }[]
  imports: { source_hcid: string; retrieved_at: string }[]
}

export function getTefcaStatus(): Promise<TefcaStatus> {
  return request('/api/patient/tefca/status')
}

export function grantTefcaConsent(version: string): Promise<TefcaStatus> {
  return request('/api/patient/tefca/consent', json({ accepted: true, notice_version: version }))
}

export function revokeTefcaConsent(): Promise<TefcaStatus> {
  return request('/api/patient/tefca/consent', { method: 'DELETE' })
}
