/** 信息源分页恢复 / 交接班接口的前端封装。 */
import { request } from './client'
import type { EntryRow } from '@/data/types'

export interface ConditionSet {
  keyword?: string | null
  status?: string | null
  filters?: Record<string, string>
}

export interface PageState {
  page: number
  status: 'pending' | 'ok' | 'failed' | 'missing' | string
  attempts: number
  count: number
  requests: number
  success: number
  failed: number
  last_error: { status?: number; code?: string; message?: string; fault_id?: string } | null
}

export interface PageRecord {
  page: number
  status: string
  attempts: number
  ids: number[]
  count: number
  first_ok_at?: string
  updated_at?: string
  last_error?: PageState['last_error']
}

export interface QueryTraceEvent {
  seq: number
  at: string
  kind: string
  query_id: string
  page: number | null
  attempt: number | null
  ok: boolean
  status: number
  count: number
}

export interface SourceQuery {
  query_id: string
  module: string
  kind: string
  conditions: ConditionSet
  size: number
  total: number
  page_count: number
  scope_ids: number[]
  pages: Record<string, PageRecord>
  trace: QueryTraceEvent[]
  downloads: Record<string, { requests: number; success: number; failed: number }>
  continuations: Array<{
    index: number
    source: string
    artifact_id?: string
    ids: number[]
    count: number
    delivered_at: string
  }>
  status: 'active' | 'completed' | string
  created_by?: string
  created_at?: string
  updated_at?: string
  fetched_ids: number[]
  fetched_count: number
  read_count: number
  pages_state: PageState[]
  page1_redownloads: number
  /** fetch_first=true 时建轮接口直接带回的第一页完整结果，避免浏览器再请求第 1 页。 */
  first_page?: PageReadResult
}

export interface PageReadResult {
  ok: boolean
  query_id: string
  page: number
  size: number
  total: number
  page_count: number
  ids: number[]
  items: EntryRow[]
  count: number
  attempt: number
  page_status: string
  round: SourceQuery
}

export interface SnapshotArtifact {
  snapshot_id: string
  kind: string
  query_id: string
  publisher: string
  endpoint?: string
  size: number
  order: number[]
  verified_ids: number[]
  ranges: Array<Record<string, unknown>>
  count: number
  verified_count: number
  checksum: string
  note?: string
  created_at: string
}

export interface ReceiptArtifact {
  receipt_id: string
  kind: string
  query_id: string
  signer: string
  endpoint?: string
  signed_ids: number[]
  ranges: Array<Record<string, unknown>>
  count: number
  checksum: string
  snapshot_id?: string
  note?: string
  created_at: string
}

export interface ChecklistItem {
  id: number
  name: string | null
  status: string | null
  provenance: Array<{ source: string; ref?: string; page?: number; actor?: string; at: string }>
  created_at: string
}

export interface Checklist {
  query_id: string
  exists: boolean
  verified_count: number
  items: ChecklistItem[]
  by_provenance: Record<string, number>
  updated_at?: string
  read_count?: number
}

export interface SyncResult {
  ok: boolean
  query_id: string
  source: string
  added: number[]
  already: number[]
  rejected: unknown[]
  page_status: { page: number; status: string; attempts: number } | null
  verified_count: number
  read_count: number
  scope_total: number
  pages: PageState[]
  message: string
}

export interface ContinueResult {
  ok: boolean
  query_id: string
  resumed_from: 'snapshot' | 'receipt' | string
  artifact_id?: string
  segment: { index: number; ids: number[]; items: EntryRow[]; count: number }
  segment_size: number
  delivered_count: number
  scope_total: number
  remaining_count: number
  reused_query: boolean
  new_round_opened: boolean
  message: string
}

export interface MovedItem {
  id: number
  name: string | null
  old_page: number | null
  new_page: number | null
  move_type: string
  signed: boolean
  unsigned: boolean
  filled_by: string | null
  filled_by_party: string
  evidence: Array<Record<string, unknown>>
}

export interface ReconcileReport {
  ok: boolean
  query_id: string
  scope_total: number
  expected_count: number
  attribution: Record<string, { filled_by: string | null; party: string; evidence: unknown[]; moved: boolean }>
  moved_items: MovedItem[]
  counts: {
    expected: number
    covered: number
    missing: number
    missing_ids: number[]
    round_read: number
    round_unique: number
    receipt_signed: number
    snapshot_verifiable: number
    checklist_verified: number
    checklist_without_evidence: number[]
    duplicate_in_round_pages: number[]
    moved: number
  }
  readings: { read_count: number; verified_count: number; signed_count: number; aligned: boolean; unrecovered_not_counted: number }
  readings_aligned: boolean
  read_count: number
  verified_count: number
  fully_covered: boolean
  signed_set: number[]
  waterfall: { query_id: string; waterfall: QueryTraceEvent[]; downloads: Record<string, unknown>; page1_redownloads: number } | null
}

export class RecoveryApiError extends Error {
  status: number
  detail: { code?: string; message?: string; page?: number; query_id?: string; [key: string]: unknown }

  constructor(status: number, detail: unknown) {
    const d = (detail && typeof detail === 'object' ? detail : {}) as RecoveryApiError['detail']
    super(typeof d.message === 'string' ? d.message : `接口返回 ${status}`)
    this.name = 'RecoveryApiError'
    this.status = status
    this.detail = d
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(path, init)
  const raw = await response.text()
  const data = raw ? (JSON.parse(raw) as unknown) : null
  if (!response.ok) {
    const detail = (data as { detail?: unknown } | null)?.detail ?? data
    throw new RecoveryApiError(response.status, detail)
  }
  return data as T
}

function post<T>(path: string, body: unknown): Promise<T> {
  return call<T>(path, { method: 'POST', body: JSON.stringify(body ?? {}) })
}

export const sourceRecoveryApi = {
  createQuery: (body: Record<string, unknown>) => post<SourceQuery>('/api/source/recovery/queries', body),
  getQuery: (queryId: string) => call<SourceQuery>(`/api/source/recovery/queries/${encodeURIComponent(queryId)}`),
  readPage: (queryId: string, page: number) =>
    call<PageReadResult>(`/api/source/recovery/queries/${encodeURIComponent(queryId)}/pages/${page}`),
  getTrace: (queryId: string) =>
    call<{ query_id: string; trace: QueryTraceEvent[]; downloads: Record<string, unknown>; page1_redownloads: number }>(
      `/api/source/recovery/queries/${encodeURIComponent(queryId)}/trace`,
    ),
  armFault: (body: Record<string, unknown>) => post<Record<string, unknown>>('/api/source/recovery/faults', body),
  clearFaults: () => call<{ ok: boolean; cleared: number }>('/api/source/recovery/faults', { method: 'DELETE' }),
  publishSnapshot: (body: Record<string, unknown>) => post<SnapshotArtifact>('/api/source/handover/snapshots', body),
  listSnapshots: (queryId?: string) =>
    call<{ items: SnapshotArtifact[] }>(
      `/api/source/handover/snapshots${queryId ? `?query_id=${encodeURIComponent(queryId)}` : ''}`,
    ),
  registerReceipt: (body: Record<string, unknown>) => post<ReceiptArtifact>('/api/source/handover/receipts', body),
  signSources: (body: Record<string, unknown>) => post<ReceiptArtifact>('/api/source/handover/sign', body),
  listReceipts: (queryId?: string) =>
    call<{ items: ReceiptArtifact[] }>(
      `/api/source/handover/receipts${queryId ? `?query_id=${encodeURIComponent(queryId)}` : ''}`,
    ),
  continueHandover: (body: Record<string, unknown>) => post<ContinueResult>('/api/source/handover/continue', body),
  syncChecklist: (body: Record<string, unknown>) => post<SyncResult>('/api/source/handover/checklist/sync', body),
  getChecklist: (queryId: string) => call<Checklist>(`/api/source/handover/checklist/${encodeURIComponent(queryId)}`),
  reconcile: (queryId: string) =>
    call<ReconcileReport>(`/api/source/handover/reconcile?query_id=${encodeURIComponent(queryId)}`),
  openRecord: (id: number) => call<EntryRow>(`/api/source/${id}`),
  ensureScenarioSources: (body: Record<string, unknown>) =>
    post<{ ok: boolean; count: number; ids: number[] }>('/api/source/recovery/scenario/sources', body),
}
