/** 路线范围协作（受限分区 / 细范围凭据 / 签收 / 核对）接口封装。 */
import { request } from './client'

async function getJson<T>(path: string): Promise<T> {
  const response = await request(path)
  if (!response.ok) throw new Error(`接口返回 ${response.status}`)
  return (await response.json()) as T
}

async function postJson<T>(path: string, body: Record<string, unknown> = {}): Promise<T> {
  const response = await request(path, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  return (await response.json()) as T
}

export type ScopeResult = {
  ok: boolean
  message?: string
  code?: string
  replayed?: boolean
  retry?: boolean
  outcome?: string
  application?: Record<string, unknown> | null
  grant?: ScopeGrant
  file?: ScopeFile
  receipt?: ScopeReceipt
  check?: ScopeCheck
  [key: string]: unknown
}

export type ScopeGrant = {
  grant_no: string
  file_no?: string
  application_no?: string | null
  group_code: string
  round_key: string
  precision: 'fine' | 'partition' | string
  precision_label?: string
  source?: string
  result_code?: string
  status: string
  credential_no?: string | null
  issued_at: string
  downloaded_at?: string | null
  download_count?: number
  signed_at?: string | null
  receipt_no?: string | null
  checksum?: string
  note?: string
  seeded?: boolean
}

export type ScopeFile = {
  文件编号: string
  checksum: string
  receipt_token?: string
  precision: string
  发放时间: string
  [key: string]: unknown
}

export type ScopeReceipt = {
  receipt_no: string
  grant_no: string
  group_code: string
  confirmed_at: string
  confirmed_by?: string
}

export type ScopeCheck = {
  check_no: string
  check_type: string
  check_type_code?: string
  group_code: string
  grant_no: string
  application_no?: string | null
  status: string
  created_at: string
  [key: string]: unknown
}

export type ScopeState = {
  ok: boolean
  policy?: {
    location_record?: Record<string, { mode: string; rule: string }>
    current_fine_holder?: ScopeGrant | null
  }
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  groups: Array<Record<string, any>>
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  credentials: Array<Record<string, any>>
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  applications: Array<Record<string, any>>
  grants: ScopeGrant[]
  receipts: ScopeReceipt[]
  checks: ScopeCheck[]
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  audit: Array<{ ts: string; action: string; actor?: string; detail: Record<string, any> }>
  counts: Record<string, number>
}

export const scopeApi = {
  state: () => getJson<ScopeState>('/api/route-scope/state'),
  reset: () => postJson<ScopeState>('/api/route-scope/reset'),
  claim: (body: Record<string, unknown>) => postJson<ScopeResult>('/api/route-scope/claims', body),
  retry: (applicationNo: string, body: Record<string, unknown> = {}) =>
    postJson<ScopeResult>(
      `/api/route-scope/applications/${encodeURIComponent(applicationNo)}/retry`,
      body,
    ),
  deliverPartition: (body: Record<string, unknown>) =>
    postJson<ScopeResult>('/api/route-scope/partition-deliveries', body),
  confirmReceipt: (body: Record<string, unknown>) =>
    postJson<ScopeResult>('/api/route-scope/receipts/confirm', body),
  submitCheck: (body: Record<string, unknown>) =>
    postJson<ScopeResult>('/api/route-scope/checks', body),
  fileUrl: (fileNo: string, format: 'json' | 'csv' = 'json') =>
    `/api/route-scope/files/${encodeURIComponent(fileNo)}/download?format=${format}`,
}
