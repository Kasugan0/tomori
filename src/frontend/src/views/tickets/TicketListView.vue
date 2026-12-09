<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PriorityTag from '@/components/PriorityTag.vue'
import StatusTag from '@/components/StatusTag.vue'
import { useIsDesktop } from '@/shared/breakpoints'
import { FAULT_TYPE_LABELS, PRIORITY_META, TICKET_STATUS_META } from '@/shared/enums'
import {
  formatDateTime,
  formatOverdueDuration,
  formatRepairDeadline,
  formatResponseDeadline,
  getPassedSlaDeadlineStage,
} from '@/shared/format'
import type { FaultTicketOut, PaginatedResponse, PriorityCode, TicketStatus } from '@/shared/types'
import { apiClient, isApiError } from '@/shared/api'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useTicketsStore } from '@/stores/tickets'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const ticketsStore = useTicketsStore()
const auth = useAuthStore()
const { isDesktop } = useIsDesktop()

const filterStatus = ref<TicketStatus | ''>(ticketsStore.filters.status ?? '')
const filterPriority = ref<PriorityCode | ''>(ticketsStore.filters.priority ?? '')
const filterOverdue = ref<'' | 'true' | 'false'>(
  ticketsStore.filters.is_sla_overdue === undefined ? '' : String(ticketsStore.filters.is_sla_overdue) as 'true' | 'false',
)
const filterKeyword = ref(ticketsStore.filters.keyword ?? '')
const currentPage = ref(ticketsStore.filters.page ?? 1)
const pageSize = ref(ticketsStore.filters.page_size ?? 20)

const statusOptions = computed(() =>
  (Object.keys(TICKET_STATUS_META) as TicketStatus[]).map((code) => ({
    value: code,
    label: TICKET_STATUS_META[code].label,
  })),
)

const priorityOptions = computed(() =>
  (Object.keys(PRIORITY_META) as PriorityCode[]).map((code) => ({
    value: code,
    label: `${PRIORITY_META[code].code} ${PRIORITY_META[code].label}`,
  })),
)

function parseBooleanQueryParam(val: unknown): '' | 'true' | 'false' {
  if (val === 'true' || val === true) return 'true'
  if (val === 'false' || val === false) return 'false'
  return ''
}

function overdueLabel(stage: FaultTicketOut['overdue_stage']): string {
  if (stage === 'RESPONSE') return 'SLA 已标记超时（响应）'
  if (stage === 'REPAIR') return 'SLA 已标记超时（维修）'
  return 'SLA 已标记超时'
}

let requestSequence = 0
let committed = {
  status: filterStatus.value,
  priority: filterPriority.value,
  overdue: filterOverdue.value,
  keyword: filterKeyword.value,
  page: currentPage.value,
  size: pageSize.value,
  filters: { ...ticketsStore.filters },
}

watch(() => auth.sessionGeneration, () => {
  requestSequence++
  filterStatus.value = ''
  filterPriority.value = ''
  filterOverdue.value = ''
  filterKeyword.value = ''
  currentPage.value = 1
  pageSize.value = 20
  committed = { status: '', priority: '', overdue: '', keyword: '', page: 1, size: 20, filters: { page: 1, page_size: 20 } }
}, { flush: 'sync' })

async function loadTickets(page = currentPage.value, size = pageSize.value): Promise<void> {
  const request = ++requestSequence
  const session = auth.sessionGeneration
  const next = {
    status: filterStatus.value,
    priority: filterPriority.value,
    overdue: filterOverdue.value,
    keyword: filterKeyword.value,
    page,
    size,
  }
  try {
    const filters = {
      ...committed.filters,
      status: next.status || undefined,
      priority: next.priority || undefined,
      is_sla_overdue: next.overdue === 'true' ? true : next.overdue === 'false' ? false : undefined,
      keyword: next.keyword.trim() || undefined,
      page: next.page,
      page_size: next.size,
    }
    ticketsStore.loadingList = true
    let result: PaginatedResponse<FaultTicketOut>
    while (true) {
      const response = await apiClient.get<PaginatedResponse<FaultTicketOut>>('/tickets', {
        params: { ...filters },
        sessionGeneration: session,
        metaFlags: { skipGlobalErrorBanner: true },
      })
      if (request !== requestSequence || session !== auth.sessionGeneration) return
      result = response.data
      const lastPage = Math.max(1, Math.ceil(result.total / next.size))
      if (filters.page <= lastPage) break
      filters.page = lastPage
    }
    next.page = filters.page
    ticketsStore.list = result.items
    ticketsStore.total = result.total
    ticketsStore.filters = filters
    committed = { ...next, filters }
    currentPage.value = next.page
    pageSize.value = next.size
  } catch (error) {
    if (request !== requestSequence || session !== auth.sessionGeneration) return
    if (isApiError(error) && error.httpStatus !== 401) useErrorBannerStore().showFromApiError(error)
    if (filterStatus.value === next.status) filterStatus.value = committed.status
    if (filterPriority.value === next.priority) filterPriority.value = committed.priority
    if (filterOverdue.value === next.overdue) filterOverdue.value = committed.overdue
    if (filterKeyword.value === next.keyword) filterKeyword.value = committed.keyword
  } finally {
    if (request === requestSequence && session === auth.sessionGeneration) ticketsStore.loadingList = false
  }
}

function handleSearch(): void {
  void loadTickets(1)
}

function handleReset(): void {
  filterStatus.value = ''
  filterPriority.value = ''
  filterOverdue.value = ''
  filterKeyword.value = ''
  void loadTickets(1)
}

function handlePageChange(page: number): void {
  void loadTickets(page)
}

function handleSizeChange(size: number): void {
  void loadTickets(1, size)
}

function goDetail(ticketId: number): void {
  void router.push(`/tickets/${ticketId}`)
}

onUnmounted(() => {
  requestSequence++
  ticketsStore.loadingList = false
})

onMounted(() => {
  const qStatus = route.query.status
  if (typeof qStatus === 'string' && qStatus in TICKET_STATUS_META) {
    filterStatus.value = qStatus as TicketStatus
  }
  const qPriority = route.query.priority
  if (typeof qPriority === 'string' && qPriority in PRIORITY_META) {
    filterPriority.value = qPriority as PriorityCode
  }
  filterOverdue.value = parseBooleanQueryParam(route.query.is_sla_overdue)
  if (typeof route.query.keyword === 'string') {
    filterKeyword.value = route.query.keyword
  }
  void loadTickets(1)
})
</script>

<template>
  <div class="ticket-list-page">
    <div class="tomori-page-header">
      <div><h1 class="tomori-page-title">故障工单列表</h1><p class="page-sub">按状态、优先级与点位查找工单，进入详情跟进处理。</p></div>
      <a-button :loading="ticketsStore.loadingList" :disabled="ticketsStore.loadingList" @click="loadTickets(currentPage)">刷新列表</a-button>
    </div>

    <!-- 筛选区 -->
    <a-card class="filter-card">
      <div class="filter-grid">
        <label class="filter-field"><span class="filter-label">工单状态</span><a-select v-model="filterStatus" allow-clear placeholder="全部状态" @change="handleSearch"><a-option v-for="opt in statusOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option></a-select></label>

        <label class="filter-field"><span class="filter-label">优先级</span><a-select v-model="filterPriority" allow-clear placeholder="全部优先级" @change="handleSearch"><a-option v-for="opt in priorityOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option></a-select></label>

        <label class="filter-field"><span class="filter-label">SLA 超时标记</span><a-select v-model="filterOverdue" allow-clear placeholder="全部 SLA 标记状态" @change="handleSearch"><a-option value="true">已标记超时</a-option><a-option value="false">未标记超时</a-option></a-select></label>

        <label class="filter-field filter-field--keyword"><span class="filter-label">关键词</span><a-input v-model="filterKeyword" placeholder="搜索工单号 / 标题 / 点位" @press-enter="handleSearch" /></label>
      </div>

      <div class="filter-actions">
        <a-button type="primary" @click="handleSearch">查询</a-button>
        <a-button @click="handleReset">重置</a-button>
      </div>
    </a-card>

    <div class="results-head"><h2>工单记录</h2><span>{{ ticketsStore.loadingList ? '正在更新…' : `共 ${ticketsStore.total} 张工单` }}</span></div>
    <!-- 列表区（v-if / v-else 互斥挂载，确保 workorder-row-* 唯一命中） -->
    <a-card v-if="isDesktop">
      <a-table :data="ticketsStore.list" :loading="ticketsStore.loadingList" :pagination="false" row-key="id" :scroll="{ x: 1100 }">
        <template #tr="{ record }"><tr :data-testid="record ? `workorder-row-${record.ticket_no}` : undefined" class="workorder-table-row" :class="{ 'is-overdue': record?.is_sla_overdue }" @click="record && goDetail(record.id)" /></template>
        <template #columns>
          <a-table-column title="工单号"><template #cell="{ record }"><div class="cell-mono">{{ record.ticket_no }}</div><div class="cell-sub">{{ formatDateTime(record.created_at) }}</div></template></a-table-column>
          <a-table-column title="优先级"><template #cell="{ record }"><PriorityTag :priority="record.priority" /></template></a-table-column>
          <a-table-column title="状态"><template #cell="{ record }"><div style="display: flex; flex-wrap: wrap; gap: 4px; align-items: center"><StatusTag :status="record.status" /><a-tag v-if="record.is_sla_overdue" color="red" size="small">{{ overdueLabel(record.overdue_stage) }}</a-tag></div></template></a-table-column>
          <a-table-column title="标题 / 点位 / 类型"><template #cell="{ record }"><div class="cell-title">{{ record.title }}</div><div v-if="record.point_code" class="cell-mono point-code">{{ record.point_code }}</div><div class="cell-sub">{{ FAULT_TYPE_LABELS[(record as FaultTicketOut).fault_type] }}<span v-if="record.point_name || record.point_code"> · {{ record.point_name || record.point_code }}</span><span v-if="record.region_name"> · {{ record.region_name }}</span></div></template></a-table-column>
          <a-table-column title="响应时限"><template #cell="{ record }"><div class="cell-deadline">{{ formatResponseDeadline(record.response_deadline_at) }}</div><div v-if="record.is_sla_overdue && record.overdue_stage === 'RESPONSE' && record.response_deadline_at" class="overdue-sub">{{ formatOverdueDuration(record.response_deadline_at) }}</div><div v-else-if="!record.is_sla_overdue && getPassedSlaDeadlineStage(record as FaultTicketOut) === 'RESPONSE'" class="cell-sub">响应截止时间已过</div></template></a-table-column>
          <a-table-column title="维修截止时间"><template #cell="{ record }"><div class="cell-deadline">{{ formatRepairDeadline(record.repair_deadline_at, record.status) }}</div><div v-if="record.is_sla_overdue && record.overdue_stage === 'REPAIR' && record.repair_deadline_at" class="overdue-sub">{{ formatOverdueDuration(record.repair_deadline_at) }}</div><div v-else-if="!record.is_sla_overdue && getPassedSlaDeadlineStage(record as FaultTicketOut) === 'REPAIR'" class="cell-sub">维修截止时间已过</div></template></a-table-column>
          <a-table-column title="返修"><template #cell="{ record }"><span v-if="record.rework_count > 0" class="rework-pill">{{ record.rework_count }} 轮</span><span v-else class="cell-sub">0</span></template></a-table-column>
          <a-table-column title="操作"><template #cell="{ record }"><a-button size="small" @click.stop="goDetail(record.id)">详情</a-button></template></a-table-column>
        </template>
        <template #empty>暂无符合条件的故障工单</template>
      </a-table>
    </a-card>

    <section v-else class="mobile-card-list">
      <a-card v-if="ticketsStore.loadingList" class="list-empty-state">加载中...</a-card>
      <a-card v-else-if="ticketsStore.list.length === 0" class="list-empty-state">
        暂无符合条件的故障工单
      </a-card>
      <a-card
        v-for="ticket in ticketsStore.list"
        v-else
        :key="ticket.id"
        :data-testid="`workorder-row-${ticket.ticket_no}`"
        class="workorder-mobile-card"
        :class="{ 'is-overdue': ticket.is_sla_overdue }"
        @click="goDetail(ticket.id)"
      >
        <div class="mobile-card-top">
          <strong class="cell-mono">{{ ticket.ticket_no }}</strong>
          <div style="display: flex; gap: 6px; align-items: center">
            <PriorityTag :priority="ticket.priority" />
            <StatusTag :status="ticket.status" />
          </div>
        </div>
        <div class="mobile-card-title">{{ ticket.title }}</div>
        <div class="cell-sub">
          {{ FAULT_TYPE_LABELS[ticket.fault_type] }}
          <span v-if="ticket.point_name || ticket.point_code">
            · {{ ticket.point_name || ticket.point_code }}
          </span>
        </div>
        <div class="mobile-card-meta">
          <div>响应时限：{{ formatResponseDeadline(ticket.response_deadline_at) }}<span v-if="ticket.is_sla_overdue && ticket.overdue_stage === 'RESPONSE' && ticket.response_deadline_at" class="overdue-sub"> {{ formatOverdueDuration(ticket.response_deadline_at) }}</span><span v-else-if="!ticket.is_sla_overdue && getPassedSlaDeadlineStage(ticket) === 'RESPONSE'" class="cell-sub"> 响应截止时间已过</span></div>
          <div>维修截止：{{ formatRepairDeadline(ticket.repair_deadline_at, ticket.status) }}<span v-if="ticket.is_sla_overdue && ticket.overdue_stage === 'REPAIR' && ticket.repair_deadline_at" class="overdue-sub"> {{ formatOverdueDuration(ticket.repair_deadline_at) }}</span><span v-else-if="!ticket.is_sla_overdue && getPassedSlaDeadlineStage(ticket) === 'REPAIR'" class="cell-sub"> 维修截止时间已过</span></div>
          <div v-if="ticket.point_code" class="cell-mono">点位 {{ ticket.point_code }}</div>
        </div>
        <div class="mobile-footer"><span v-if="ticket.is_sla_overdue" class="overdue-sub">{{ overdueLabel(ticket.overdue_stage) }}</span><span v-else class="cell-sub">返修 {{ ticket.rework_count }} 轮</span><a-button @click.stop="goDetail(ticket.id)">查看工单</a-button></div>
      </a-card>
    </section>

    <!-- 分页 -->
    <div v-if="ticketsStore.total > 0" class="pagination-wrap">
      <a-pagination :current="currentPage" :page-size="pageSize" :total="ticketsStore.total" :auto-adjust="false" :page-size-options="[10, 20, 50]" show-total show-page-size @change="handlePageChange" @page-size-change="handleSizeChange" />
    </div>
  </div>
</template>

<style scoped>
.ticket-list-page { min-width: 0; }
.page-sub { margin: 4px 0 0; font-size: 13px; color: var(--tomori-text-secondary); }
.filter-card { margin-bottom: 0; }
.filter-grid { display: grid; grid-template-columns: repeat(3, minmax(120px, 1fr)) minmax(220px, 1.5fr); gap: 16px; }
.filter-field { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.filter-label { font-size: 13px; font-weight: 500; color: var(--tomori-text-secondary); }
.filter-actions { display: flex; gap: 8px; margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--tomori-border); }
.results-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin: 20px 0 10px; }
.results-head h2 { font-size: 16px; font-weight: 600; margin: 0; }
.results-head span { font-size: 13px; color: var(--tomori-text-muted); }
.table-scroll-wrap { overflow-x: auto; }
.workorder-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.workorder-table th, .workorder-table td { padding: 14px 12px; border-bottom: 1px solid var(--tomori-border); text-align: left; vertical-align: top; }
.workorder-table th { background: #f2f3f5; color: var(--tomori-text-secondary); font-size: 14px; font-weight: 500; white-space: nowrap; }
.workorder-table-row { cursor: pointer; transition: background-color 0.15s; }
.workorder-table-row:hover { background-color: #f7faff; }
.workorder-table-row.is-overdue td:first-child { border-left: 3px solid var(--tomori-danger); }
.workorder-mobile-card { cursor: pointer; }
.workorder-mobile-card.is-overdue { border-left: 3px solid var(--tomori-danger); }
.mobile-card-top { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.mobile-card-top > div { flex-wrap: wrap; }
.mobile-card-title { font-size: 16px; font-weight: 500; margin-bottom: 4px; overflow-wrap: anywhere; }
.mobile-card-meta { margin-top: 12px; padding: 12px; border-radius: 4px; background: var(--tomori-surface-muted); font-size: 13px; color: var(--tomori-text-secondary); display: flex; flex-direction: column; gap: 6px; }
.mobile-footer { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
.mobile-footer button { min-height: 44px; }
.cell-mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 13px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.cell-title { font-weight: 500; color: var(--tomori-text); min-width: 160px; overflow-wrap: anywhere; }
.cell-sub { font-size: 12px; color: var(--tomori-text-muted); margin-top: 4px; }
.point-code { margin-top: 4px; color: var(--tomori-text-secondary); }
.cell-deadline { font-size: 12px; min-width: 158px; font-variant-numeric: tabular-nums; }
.cell-center { text-align: center; }
.overdue-sub { color: var(--tomori-danger); font-size: 12px; margin-top: 4px; }
.rework-pill { display: inline-block; padding: 2px 8px; border-radius: 4px; background: #ffece8; color: var(--tomori-danger); font-size: 12px; font-weight: 500; }
.list-empty-state { padding: 32px 16px; text-align: center; color: var(--tomori-text-muted); font-size: 14px; }
.pagination-wrap { display: flex; justify-content: flex-end; margin-top: 16px; overflow-x: auto; }
@media (max-width: 1199px) { .filter-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 560px) { .filter-grid { grid-template-columns: 1fr; } .pagination-wrap { justify-content: flex-start; } }
</style>
