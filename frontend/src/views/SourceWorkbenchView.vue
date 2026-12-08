<template>
  <section class="page source-recovery-page" data-module="source">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}分页读取中断可从失败页续读，点选来源可跨页带入交接班。</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <!-- 可恢复瀑布流状态条：查询号、已读/已核计数、每页状态与失败重试 -->
    <section class="recovery-bar" data-testid="recovery-bar" aria-live="polite">
      <div class="recovery-metrics">
        <span class="recovery-metric">查询号
          <code data-testid="query-id" class="query-id">{{ query?.query_id ?? '未建立' }}</code>
        </span>
        <span class="recovery-metric">已读到
          <strong data-testid="read-count">{{ readCount }}</strong>
          / {{ query?.total ?? '—' }} 条
        </span>
        <span class="recovery-metric">交接已核
          <strong data-testid="verified-count">{{ checklist?.verified_count ?? 0 }}</strong>
          条
        </span>
        <span class="recovery-metric">跨页已选
          <strong data-testid="selected-count">{{ selectedCountValue }}</strong>
          个来源
        </span>
      </div>

      <div class="page-chips" data-testid="page-chips">
        <span
          v-for="chip in pageChips"
          :key="chip.page"
          class="page-chip"
          :class="`is-${chip.status}`"
          :data-testid="`page-state-${chip.page}`"
          :data-status="chip.status"
        >
          第{{ chip.page }}页 · {{ chip.count }}条 · {{ statusLabel(chip.status) }}
          <button
            v-if="chip.status === 'failed'"
            class="link chip-retry"
            type="button"
            :data-testid="`retry-page-${chip.page}`"
            :disabled="busy"
            @click="retryPage(chip.page)"
          >
            从本页重试
          </button>
        </span>
        <span v-if="!pageChips.length" class="muted">建立查询后按每页 200 条瀑布读取</span>
      </div>

      <div class="recovery-actions">
        <button
          class="btn primary"
          data-testid="continue-loading"
          type="button"
          :disabled="busy || !query"
          @click="continueLoading"
        >
          从失败处接着取
        </button>
        <button
          class="btn"
          data-testid="drill-503"
          type="button"
          :disabled="busy"
          @click="drillFailure"
        >
          演练：第2页返回503
        </button>
        <button class="btn ghost" data-testid="new-query" type="button" :disabled="busy" @click="startQuery">
          按当前条件重新查询
        </button>
        <button class="btn ghost" data-testid="clear-selection" type="button" @click="clearSelection">
          清空跨页已选
        </button>
      </div>

      <p v-if="errorMessage" class="error-text recovery-error" data-testid="recovery-error">{{ errorMessage }}</p>
      <p v-if="notice" class="notice-text" data-testid="recovery-notice">{{ notice }}</p>
    </section>

    <form class="filter-bar" @submit.prevent="startQuery">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit" :disabled="busy">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll">
      <table class="data-table source-table">
        <thead>
          <tr>
            <th class="check-col">
              <input
                type="checkbox"
                data-testid="select-all"
                aria-label="全选当前已读行"
                :checked="allLoadedSelected"
                @change="onSelectAllChange"
              />
            </th>
            <th v-for="column in meta.fields" :key="column">{{ column }}</th>
            <th>当前状态</th>
            <th>原件</th>
            <th>可执行动作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in rows"
            :key="String(row.id)"
            :data-testid="`row-${row.id}`"
            :data-status="String(row.status)"
          >
            <td class="check-col">
              <input
                type="checkbox"
                :data-testid="`select-row-${row.id}`"
                :checked="isSelected(Number(row.id))"
                :aria-label="`选择来源 ${row['源名称'] ?? row.id}`"
                @change="toggleSelected(Number(row.id))"
              />
            </td>
            <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
            <td>{{ row.status }}</td>
            <td>
              <button class="link" type="button" :data-testid="`open-record-${row.id}`" @click="openRecord(row)">
                打开原件
              </button>
            </td>
            <td class="row-actions">
              <button
                v-for="action in meta.actions"
                :key="action"
                class="link"
                type="button"
                :data-testid="`action-${row.id}-${action}`"
                @click="runAction(action, row)"
              >
                {{ action }}
              </button>
            </td>
          </tr>
          <tr v-if="!rows.length">
            <td :colspan="meta.fields.length + 4" class="empty-state">
              {{ loading ? '正在读取信息源…' : `暂无${meta.name}数据，可先登记${meta.entity}` }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 交接班：清单同步、快照/收据工件、凭任一端续读、覆盖核对与移动项归属 -->
    <section class="handover-panel" data-testid="handover-panel">
      <h3>交接班核对</h3>
      <p class="handover-hint">
        恢复读取的编号会按查询号同步到交接清单；坏页不产生编号。旧快照与接班收据可分别登记，
        任一端带可核验范围时都能凭原查询号续出新的一段。
      </p>
      <div class="handover-actions">
        <button class="btn primary" data-testid="sync-round" type="button" :disabled="busy || !query" @click="syncRound">
          同步本轮已取编号
        </button>
        <button class="btn" data-testid="sync-selected" type="button" :disabled="busy || !query" @click="syncSelected">
          同步跨页已选（{{ selectedCountValue }}）
        </button>
        <button class="btn" data-testid="register-receipt" type="button" :disabled="busy || !query" @click="registerReceipt">
          登记接班收据（已选）
        </button>
        <button class="btn" data-testid="publish-snapshot" type="button" :disabled="busy || !query" @click="publishSnapshot">
          发布排序快照
        </button>
        <button class="btn" data-testid="continue-from-snapshot" type="button" :disabled="busy || !query" @click="continueFrom('snapshot')">
          凭快照续读一段
        </button>
        <button class="btn" data-testid="continue-from-receipt" type="button" :disabled="busy || !query" @click="continueFrom('receipt')">
          凭收据续读一段
        </button>
        <button class="btn" data-testid="reconcile" type="button" :disabled="busy || !query" @click="runReconcile">
          核对401覆盖与移动项
        </button>
      </div>

      <div class="handover-summary" data-testid="handover-summary">
        <span>交接清单已纳入：<strong data-testid="checklist-count">{{ checklist?.verified_count ?? 0 }}</strong> 个编号</span>
        <span v-if="report" class="reconcile-line" data-testid="reconcile-summary">
          覆盖 {{ report.counts.covered }}/{{ report.counts.expected }}；
          接班签过 {{ report.counts.receipt_signed }}；
          本轮读到 {{ report.counts.round_read }}；
          读数对齐：{{ report.readings.aligned ? '是' : '否' }}；
          完全覆盖：{{ report.fully_covered ? '是' : '否' }}
        </span>
      </div>

      <div v-if="checklist && checklist.items.length" class="checklist-ids" data-testid="checklist-ids">
        <span
          v-for="item in checklist.items"
          :key="item.id"
          class="id-chip"
          :data-testid="`checklist-id-${item.id}`"
          :title="provenanceTitle(item)"
        >
          {{ item.id }}<small>{{ item.name ?? '原件缺失' }}</small>
        </span>
      </div>

      <div v-if="report" class="reconcile-box" data-testid="reconcile-report">
        <h4>跨页移动项与补上方（由记录确定）</h4>
        <table v-if="report.moved_items.length" class="data-table moved-table">
          <thead>
            <tr>
              <th>编号</th>
              <th>名称</th>
              <th>原排序页</th>
              <th>更正后页</th>
              <th>移动类型</th>
              <th>签核状态</th>
              <th>补上的一方</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="moved in report.moved_items" :key="moved.id" :data-testid="`moved-${moved.id}`">
              <td>{{ moved.id }}</td>
              <td>{{ moved.name ?? '—' }}</td>
              <td>第 {{ moved.old_page }} 页</td>
              <td>第 {{ moved.new_page }} 页</td>
              <td>{{ moveTypeLabel(moved.move_type) }}</td>
              <td>{{ moved.signed ? '已签' : '未签' }}</td>
              <td><span :data-testid="`moved-by-${moved.id}`">{{ moved.filled_by_party }}</span></td>
            </tr>
          </tbody>
        </table>
        <p v-else class="muted">当前排序与原快照之间没有跨页移动项。</p>
        <p v-if="report.counts.missing_ids.length" class="error-text" data-testid="missing-ids">
          尚未恢复、不计入已核的编号：{{ report.counts.missing_ids.join('、') }}
        </p>
      </div>
    </section>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            :required="meta.fields.slice(0, 3).includes(field)"
          />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="showRecord" class="modal-backdrop" data-testid="record-modal" @click.self="showRecord = false">
      <div class="modal record-modal" data-testid="record-detail">
        <h3>信息源原件 <span data-testid="record-id">#{{ recordData?.id ?? recordId }}</span></h3>
        <p v-if="recordLoading" class="muted">正在打开登记原件…</p>
        <template v-else-if="recordData">
          <dl class="record-fields">
            <div v-for="field in meta.fields" :key="field" class="record-field">
              <dt>{{ field }}</dt>
              <dd>{{ recordData[field] ?? '—' }}</dd>
            </div>
            <div class="record-field">
              <dt>当前状态</dt>
              <dd>{{ recordData.status }}</dd>
            </div>
          </dl>
          <div class="page-actions">
            <a v-if="String(recordData.URL || '').startsWith('http')" class="btn" :href="String(recordData.URL)" target="_blank" rel="noreferrer">
              访问 URL
            </a>
            <button class="btn primary" type="button" @click="showRecord = false">关闭</button>
          </div>
        </template>
        <p v-else class="error-text" data-testid="record-error">原件读取失败</p>
      </div>
    </div>

    <footer class="page-foot">
      <span>共 {{ query?.total ?? 0 }} 条{{ meta.name }}记录（查询号 {{ query?.query_id ?? '—' }}）</span>
      <span class="foot-hint">失败页可原地重试；切换源名称会建立新查询号，旧续读范围不会混入。</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import {
  RecoveryApiError,
  sourceRecoveryApi,
  type Checklist,
  type ReconcileReport,
  type ReceiptArtifact,
  type SnapshotArtifact,
  type SourceQuery,
} from '@/api/source-recovery'
import type { EntryRow } from '@/data/types'
import {
  clearSelection,
  isSelected,
  selectedSourceIds,
  selectIds,
  toggleSelected,
} from '@/composables/source-selection'

const meta = moduleMeta('source')
const filterFields = meta.fields.slice(0, 3)

const filters = ref<Record<string, string>>({})
const query = ref<SourceQuery | null>(null)
const rows = ref<EntryRow[]>([])
const checklist = ref<Checklist | null>(null)
const report = ref<ReconcileReport | null>(null)
const snapshots = ref<SnapshotArtifact[]>([])
const receipts = ref<ReceiptArtifact[]>([])

const loading = ref(false)
const busy = ref(false)
const errorMessage = ref('')
const notice = ref('')
const pageErrorMap = ref<Record<number, RecoveryApiError | null>>({})

const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

const showRecord = ref(false)
const recordLoading = ref(false)
const recordData = ref<EntryRow | null>(null)
const recordId = ref<number | null>(null)

let runGeneration = 0
let noticeTimer: ReturnType<typeof setTimeout> | undefined

const selectedCountValue = computed(() => selectedSourceIds.value.size)
const readCount = computed(() => query.value?.read_count ?? rows.value.length)
const allLoadedSelected = computed(
  () => rows.value.length > 0 && rows.value.every((row) => selectedSourceIds.value.has(Number(row.id))),
)

const stats = computed(() => [
  { label: meta.metrics[0], value: query.value?.total ?? 0 },
  {
    label: meta.metrics[1],
    value: rows.value.filter((row) => row.status === meta.statuses[1]).length,
  },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) =>
      row.status === (meta.statuses.includes('已确认') ? '已确认' : meta.statuses[meta.statuses.length - 1]),
    ).length,
  },
])

const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

const pageChips = computed(() => query.value?.pages_state ?? [])

function errorText(error: unknown): string {
  if (error instanceof RecoveryApiError) {
    return `${error.message}（HTTP ${error.status}${error.detail.code ? ` · ${error.detail.code}` : ''}）`
  }
  if (error instanceof Error) return error.message
  return '操作失败，请稍后重试'
}

function showNotice(message: string): void {
  notice.value = message
  if (noticeTimer) clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => {
    notice.value = ''
  }, 7000)
}

function statusLabel(status: string): string {
  if (status === 'ok') return '已读取'
  if (status === 'failed') return '读取失败'
  if (status === 'pending') return '待读取'
  if (status === 'missing') return '未建立'
  return status
}

function moveTypeLabel(type: string): string {
  if (type === 'into_first_page') return '移入首页'
  if (type === 'toward_last_page') return '移向末页'
  if (type === 'cross_page') return '跨页移动'
  return type
}

function provenanceTitle(item: Checklist['items'][number]): string {
  return item.provenance
    .map((p) => `${p.source}${p.page ? ` · 第${p.page}页` : ''} · ${p.actor ?? ''} · ${p.at}`)
    .join('\n')
}

function conditionsFromFilters(): Record<string, string> {
  const conditions: Record<string, string> = {}
  for (const field of filterFields) {
    const value = (filters.value[field] ?? '').trim()
    if (value) conditions[field] = value
  }
  return conditions
}

/** 按读取顺序追加新行并按编号去重（跨页/续读段不重复出现）。 */
function mergeItems(items: EntryRow[]): void {
  const existing = new Set(rows.value.map((row) => Number(row.id)))
  const appended = items.filter((item) => !existing.has(Number(item.id)))
  if (appended.length) rows.value = [...rows.value, ...appended]
}

async function refreshArtifacts(): Promise<void> {
  if (!query.value) return
  const qid = query.value.query_id
  const [snapRes, receiptRes] = await Promise.all([
    sourceRecoveryApi.listSnapshots(qid),
    sourceRecoveryApi.listReceipts(qid),
  ])
  snapshots.value = snapRes.items
  receipts.value = receiptRes.items
}

async function refreshChecklist(): Promise<void> {
  if (!query.value) return
  checklist.value = await sourceRecoveryApi.getChecklist(query.value.query_id)
}

/** 从指定页开始顺序瀑布读取；某页失败即停，保留已读行并等待同查询号重试。 */
async function advanceWaterfall(startPage: number, generation: number): Promise<void> {
  const current = query.value
  if (!current) return
  for (let page = startPage; page <= current.page_count; page += 1) {
    if (generation !== runGeneration) return
    const state = query.value?.pages_state.find((item) => item.page === page)
    if (state?.status === 'ok') continue
    try {
      const result = await sourceRecoveryApi.readPage(current.query_id, page)
      if (generation !== runGeneration) return
      mergeItems(result.items)
      query.value = result.round
      pageErrorMap.value[page] = null
    } catch (error) {
      if (generation !== runGeneration) return
      const apiError = error instanceof RecoveryApiError ? error : null
      pageErrorMap.value[page] = apiError
      const readSoFar = query.value?.fetched_count ?? rows.value.length
      errorMessage.value =
        `第 ${page} 页暂时读取失败${apiError ? `（HTTP ${apiError.status}）` : ''}：${errorText(error)}。` +
        `已读到的 ${readSoFar} 行已保留，可使用原查询号从第 ${page} 页重试，不会重读第 1 页。`
      try {
        query.value = await sourceRecoveryApi.getQuery(current.query_id)
      } catch {
        // 保留现有轮次状态即可。
      }
      return
    }
  }
  if (generation === runGeneration && query.value) {
    query.value = await sourceRecoveryApi.getQuery(query.value.query_id)
    showNotice(`本轮 ${query.value.fetched_count} 个编号已全部读取，401 个编号各出现一次可核对`)
  }
}

/** 建立新的查询轮次（查询按钮 / 重置 / 登记后）。 */
async function startQuery(): Promise<void> {
  const generation = ++runGeneration
  errorMessage.value = ''
  notice.value = ''
  pageErrorMap.value = {}
  query.value = null
  rows.value = []
  checklist.value = null
  report.value = null
  snapshots.value = []
  receipts.value = []
  loading.value = true
  busy.value = true
  try {
    const q = await sourceRecoveryApi.createQuery({
      size: 200,
      fetch_first: true,
      conditions: conditionsFromFilters(),
    })
    if (generation !== runGeneration) return
    query.value = q
    if (q.first_page?.items?.length) mergeItems(q.first_page.items)
    await advanceWaterfall(2, generation)
    if (generation === runGeneration) {
      await Promise.all([refreshArtifacts(), refreshChecklist()])
    }
  } catch (error) {
    if (generation === runGeneration) errorMessage.value = errorText(error)
  } finally {
    if (generation === runGeneration) {
      loading.value = false
      busy.value = false
    }
  }
}

/** 重试指定失败页（同一 query_id、同一条件），成功后继续后续页。 */
async function retryPage(page: number): Promise<void> {
  if (!query.value || busy.value) return
  const generation = runGeneration
  busy.value = true
  errorMessage.value = ''
  pageErrorMap.value[page] = null
  try {
    await advanceWaterfall(page, generation)
    if (!pageErrorMap.value[page]) showNotice(`第 ${page} 页已在原查询下重试成功`)
  } finally {
    busy.value = false
  }
}

/** “从失败处接着取”：定位第一个失败/待读页并重试。 */
function continueLoading(): void {
  const q = query.value
  if (!q) {
    void startQuery()
    return
  }
  const bad = q.pages_state.find((item) => item.status === 'failed' || item.status === 'pending')
  void retryPage(bad?.page ?? q.page_count + 1)
}

/** 一键演练：新查询 → 注入第 2 页一次性 503 → 读第 1 页 → 瀑布在第 2 页中断。 */
async function drillFailure(): Promise<void> {
  const generation = ++runGeneration
  errorMessage.value = ''
  notice.value = ''
  pageErrorMap.value = {}
  query.value = null
  rows.value = []
  checklist.value = null
  report.value = null
  loading.value = true
  busy.value = true
  try {
    const q = await sourceRecoveryApi.createQuery({
      size: 200,
      fetch_first: false,
      conditions: conditionsFromFilters(),
    })
    if (generation !== runGeneration) return
    query.value = q
    await sourceRecoveryApi.armFault({ page: 2, times: 1, status: 503, query_id: q.query_id })
    const first = await sourceRecoveryApi.readPage(q.query_id, 1)
    if (generation !== runGeneration) return
    mergeItems(first.items)
    query.value = first.round
    await advanceWaterfall(2, generation)
  } catch (error) {
    if (generation === runGeneration) errorMessage.value = errorText(error)
  } finally {
    if (generation === runGeneration) {
      loading.value = false
      busy.value = false
    }
  }
}

function resetFilters(): void {
  filters.value = {}
  void startQuery()
}

function onSelectAllChange(event: Event): void {
  const checked = (event.target as HTMLInputElement).checked
  selectIds(rows.value.map((row) => Number(row.id)), checked)
}

async function exportRows(): Promise<void> {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate(): void {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate(): Promise<void> {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await startQuery()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow): Promise<void> {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    if (result.entry) {
      const index = rows.value.findIndex((item) => Number(item.id) === Number(row.id))
      if (index >= 0) rows.value[index] = result.entry as EntryRow
    }
    showNotice(result.message)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function openRecord(row: EntryRow): Promise<void> {
  recordId.value = Number(row.id)
  recordData.value = null
  recordLoading.value = true
  showRecord.value = true
  try {
    recordData.value = await sourceRecoveryApi.openRecord(Number(row.id))
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    recordLoading.value = false
  }
}

function currentScopeSelectedIds(): number[] {
  const scope = new Set(query.value?.scope_ids ?? [])
  return [...selectedSourceIds.value].filter((id) => scope.has(id))
}

async function syncRound(): Promise<void> {
  if (!query.value || busy.value) return
  busy.value = true
  errorMessage.value = ''
  try {
    const result = await sourceRecoveryApi.syncChecklist({ query_id: query.value.query_id, source: 'round' })
    await refreshChecklist()
    showNotice(result.message)
    if (result.page_status?.status === 'failed') errorMessage.value = result.message
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function syncSelected(): Promise<void> {
  if (!query.value || busy.value) return
  const ids = currentScopeSelectedIds()
  if (!ids.length) {
    showNotice('当前查询范围内还没有已点选来源，请先在表格中勾选（选择会跨页保留）')
    return
  }
  busy.value = true
  errorMessage.value = ''
  try {
    const result = await sourceRecoveryApi.syncChecklist({
      query_id: query.value.query_id,
      source: 'selection',
      ids,
      actor: '接班值班员',
    })
    await refreshChecklist()
    showNotice(result.message)
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function registerReceipt(): Promise<void> {
  if (!query.value || busy.value) return
  const ids = currentScopeSelectedIds()
  if (!ids.length) {
    showNotice('请先跨页勾选要交给接班端签核的来源')
    return
  }
  busy.value = true
  errorMessage.value = ''
  try {
    const receipt = await sourceRecoveryApi.registerReceipt({
      query_id: query.value.query_id,
      signed_ids: ids,
      signer: '接班端（跨页点选）',
    })
    await refreshArtifacts()
    showNotice(`接班收据 ${receipt.receipt_id} 已登记，记录实际签过 ${receipt.count} 个编号`)
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function publishSnapshot(): Promise<void> {
  if (!query.value || busy.value) return
  busy.value = true
  errorMessage.value = ''
  try {
    const q = query.value
    const firstPageIds = q.pages['1']?.ids?.length ? q.pages['1'].ids : q.scope_ids.slice(0, q.size)
    const snap = await sourceRecoveryApi.publishSnapshot({
      query_id: q.query_id,
      order: q.scope_ids,
      verified_ids: firstPageIds,
      size: q.size,
      publisher: '上一班（原排序快照）',
    })
    await refreshArtifacts()
    showNotice(`旧排序快照 ${snap.snapshot_id} 已发布，含 ${snap.count} 个顺序编号、首批可核验 ${snap.verified_count} 个`)
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function continueFrom(kind: 'snapshot' | 'receipt'): Promise<void> {
  if (!query.value || busy.value) return
  busy.value = true
  errorMessage.value = ''
  try {
    await refreshArtifacts()
    const artifact = kind === 'snapshot' ? snapshots.value[snapshots.value.length - 1] : receipts.value[receipts.value.length - 1]
    if (!artifact) {
      errorMessage.value = `当前查询号下还没有${kind === 'snapshot' ? '旧排序快照' : '接班收据'}；该工件可由对应一端先登记上线后再续读`
      return
    }
    const body: Record<string, unknown> = { query_id: query.value.query_id, segment_size: 200 }
    if (kind === 'snapshot') body.snapshot_id = (artifact as SnapshotArtifact).snapshot_id
    else body.receipt_id = (artifact as ReceiptArtifact).receipt_id
    const result = await sourceRecoveryApi.continueHandover(body)
    mergeItems(result.segment.items)
    query.value = await sourceRecoveryApi.getQuery(query.value.query_id)
    showNotice(result.message)
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    busy.value = false
  }
}

async function runReconcile(): Promise<void> {
  if (!query.value || busy.value) return
  busy.value = true
  errorMessage.value = ''
  try {
    report.value = await sourceRecoveryApi.reconcile(query.value.query_id)
    await refreshChecklist()
    const c = report.value.counts
    showNotice(`核对完成：401 个编号覆盖 ${c.covered}，缺号 ${c.missing}，跨页移动 ${c.moved} 项，读数对齐 ${report.value.readings.aligned ? '是' : '否'}`)
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  void startQuery()
})
</script>

<style scoped>
.recovery-bar {
  background: #fff;
  border: 1px solid var(--border, #ccdad7);
  border-radius: 10px;
  padding: 12px 14px;
  margin: 12px 0;
  display: grid;
  gap: 10px;
}
.recovery-metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 18px;
  font-size: 13px;
  color: var(--muted, #4d6367);
  align-items: center;
}
.recovery-metric strong {
  color: #182d31;
  font-size: 16px;
  margin: 0 2px;
}
.query-id {
  background: #f1f5f1;
  border: 1px solid var(--border, #ccdad7);
  border-radius: 6px;
  padding: 2px 8px;
  font-size: 12px;
  color: #166554;
}
.page-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.page-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--border, #ccdad7);
  border-radius: 999px;
  padding: 4px 12px;
  font-size: 12px;
  background: #f8faf8;
}
.page-chip.is-ok {
  border-color: #9bd3b4;
  background: #eefaf3;
  color: #14532d;
}
.page-chip.is-failed {
  border-color: #f0a8a2;
  background: #fef3f2;
  color: #b42318;
}
.page-chip.is-pending,
.page-chip.is-missing {
  color: var(--muted, #4d6367);
}
.chip-retry {
  font-size: 12px;
  padding: 0;
  min-height: auto;
  color: #b42318;
  text-decoration: underline;
  background: none;
  border: none;
  cursor: pointer;
}
.recovery-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.recovery-error {
  margin: 0;
  font-size: 13px;
}
.notice-text {
  margin: 0;
  color: #166554;
  font-size: 13px;
  background: #eefaf3;
  border: 1px solid #9bd3b4;
  border-radius: 6px;
  padding: 6px 10px;
}
.check-col {
  width: 34px;
  text-align: center;
}
.check-col input {
  width: 16px;
  height: 16px;
  cursor: pointer;
}
.handover-panel {
  background: #fff;
  border: 1px solid var(--border, #ccdad7);
  border-radius: 10px;
  padding: 16px;
  margin: 16px 0 24px;
}
.handover-panel h3 {
  margin: 0 0 6px;
  font-size: 17px;
}
.handover-hint {
  margin: 0 0 12px;
  font-size: 12px;
  color: var(--muted, #4d6367);
}
.handover-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.handover-summary {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  margin-top: 12px;
  font-size: 13px;
  color: var(--muted, #4d6367);
}
.handover-summary strong {
  color: #166554;
  font-size: 16px;
}
.reconcile-line {
  color: #182d31;
}
.checklist-ids {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 12px;
  max-height: 180px;
  overflow: auto;
  padding: 8px;
  background: #f8faf8;
  border-radius: 8px;
}
.id-chip {
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  border: 1px solid var(--border, #ccdad7);
  border-radius: 6px;
  padding: 2px 8px;
  font-size: 12px;
  background: #fff;
  line-height: 1.3;
}
.id-chip small {
  color: var(--muted, #4d6367);
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.reconcile-box {
  margin-top: 14px;
  border-top: 1px dashed var(--border, #ccdad7);
  padding-top: 12px;
}
.reconcile-box h4 {
  margin: 0 0 8px;
  font-size: 15px;
}
.moved-table {
  font-size: 12px;
}
.muted {
  color: var(--muted, #4d6367);
  font-size: 13px;
}
.record-modal {
  width: min(640px, 100%);
}
.record-fields {
  margin: 0 0 14px;
}
.record-field {
  display: grid;
  grid-template-columns: 110px 1fr;
  gap: 10px;
  border-bottom: 1px solid var(--border, #ccdad7);
  padding: 6px 0;
  font-size: 13px;
}
.record-field dt {
  color: var(--muted, #4d6367);
}
.record-field dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.foot-hint {
  color: var(--muted, #4d6367);
}
@media (max-width: 720px) {
  .record-field {
    grid-template-columns: 90px 1fr;
  }
  .recovery-metrics {
    gap: 10px;
  }
}
</style>
