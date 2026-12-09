<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import PriorityTag from '@/components/PriorityTag.vue'
import StatusTag from '@/components/StatusTag.vue'
import { FAULT_TYPE_LABELS } from '@/shared/enums'
import {
  formatDateTime,
  formatOverdueDuration,
  formatRepairDeadline,
  isDeadlinePast,
} from '@/shared/format'
import type { DispatchRecordOut, DispatchStatus, PriorityCode } from '@/shared/types'
import { useDispatchesStore } from '@/stores/dispatches'

type WorkbenchTab = 'ALL' | 'PENDING_ACCEPT' | 'ACCEPTED' | 'COMPLETED'

const router = useRouter()
const dispatchesStore = useDispatchesStore()

const activeTab = ref<WorkbenchTab>('ALL')
const tabsElement = ref<HTMLElement | null>(null)

const PRIORITY_RANK: Record<PriorityCode, number> = {
  P1: 1,
  P2: 2,
  P3: 3,
  P4: 4,
}

const tabs: ReadonlyArray<{ key: WorkbenchTab; label: string }> = [
  { key: 'ALL', label: '全部派工' },
  { key: 'PENDING_ACCEPT', label: '待接单' },
  { key: 'ACCEPTED', label: '维修中' },
  { key: 'COMPLETED', label: '已完工' },
]

function handleTabKey(event: KeyboardEvent): void {
  const index = tabs.findIndex((tab) => tab.key === activeTab.value)
  let next: number
  if (event.key === 'ArrowRight') next = (index + 1) % tabs.length
  else if (event.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = tabs.length - 1
  else return
  event.preventDefault()
  activeTab.value = tabs[next].key
  void nextTick(() => tabsElement.value?.querySelector<HTMLElement>(`[data-tab="${activeTab.value}"]`)?.focus())
}

function countForTab(tab: WorkbenchTab): number {
  if (tab === 'ALL') return dispatchesStore.myDispatches.length
  return dispatchesStore.myDispatches.filter((d) => d.status === (tab as DispatchStatus)).length
}

function getEffectiveDeadlineMs(d: DispatchRecordOut): number {
  const iso = d.repair_deadline_at ?? d.accept_deadline_at
  const ms = new Date(iso).getTime()
  return Number.isNaN(ms) ? Number.MAX_SAFE_INTEGER : ms
}

function isAcceptOverdue(d: DispatchRecordOut): boolean {
  return d.status === 'PENDING_ACCEPT' && isDeadlinePast(d.accept_deadline_at)
}

function isRepairOverdue(d: DispatchRecordOut): boolean {
  return (d.status === 'PENDING_ACCEPT' || d.status === 'ACCEPTED') && isDeadlinePast(d.repair_deadline_at)
}

function isDispatchOverdue(d: DispatchRecordOut): boolean {
  return isAcceptOverdue(d) || isRepairOverdue(d)
}

const filteredDispatches = computed<DispatchRecordOut[]>(() => {
  const base =
    activeTab.value === 'ALL'
      ? [...dispatchesStore.myDispatches]
      : dispatchesStore.myDispatches.filter((d) => d.status === activeTab.value)

  return base.sort((a, b) => {
    const rankA = a.ticket_priority ? PRIORITY_RANK[a.ticket_priority] : 99
    const rankB = b.ticket_priority ? PRIORITY_RANK[b.ticket_priority] : 99
    if (rankA !== rankB) return rankA - rankB
    return getEffectiveDeadlineMs(a) - getEffectiveDeadlineMs(b)
  })
})

async function loadMyDispatches(): Promise<void> {
  try {
    await dispatchesStore.fetchMine({ page_size: 100 })
  } catch {
    // 全局错误横幅已在拦截器处理
  }
}

function goDetail(dispatchId: number): void {
  void router.push(`/repairs/${dispatchId}`)
}

onMounted(() => {
  void loadMyDispatches()
})
</script>

<template>
  <div class="repair-workbench-page">
    <div class="tomori-page-header">
      <div><h1 class="tomori-page-title">我的维修待办</h1><p class="page-sub">按优先级和截止时间排列。选择任务后接单、到场并完成现场处置。</p></div>
      <a-button :loading="dispatchesStore.loading" :disabled="dispatchesStore.loading" @click="loadMyDispatches">
        {{ dispatchesStore.loading ? '刷新中...' : '刷新待办' }}
      </a-button>
    </div>

    <!-- 状态筛选标签 -->
    <div ref="tabsElement" class="workbench-tabs" role="tablist" aria-label="派工状态" @keydown="handleTabKey">
      <a-button
        v-for="tab in tabs"
        :id="`workbench-tab-${tab.key}`"
        :key="tab.key"
        :data-tab="tab.key"
        role="tab"
        aria-controls="workbench-panel"
        :aria-selected="activeTab === tab.key"
        :tabindex="activeTab === tab.key ? 0 : -1"
        :type="activeTab === tab.key ? 'primary' : 'text'"
        @click="activeTab = tab.key"
      >
        {{ tab.label }} ({{ countForTab(tab.key) }})
      </a-button>
    </div>
    <div id="workbench-panel" role="tabpanel" :aria-labelledby="`workbench-tab-${activeTab}`">
      <a-card v-if="dispatchesStore.loading && dispatchesStore.myDispatches.length === 0" class="empty-box">
        正在加载我的派工单...
      </a-card>

      <a-card v-else-if="filteredDispatches.length === 0" class="empty-box">
        当前分类暂无派工单
      </a-card>

      <div v-else class="dispatch-card-grid">
        <a-card
          v-for="d in filteredDispatches"
          :key="d.id"
          :data-testid="`repair-row-${d.id}`"
          class="dispatch-card"
          :class="{ 'is-overdue-card': isDispatchOverdue(d) }"
          @click="goDetail(d.id)"
        >
          <div class="dispatch-card-top">
            <div class="dispatch-no-wrap">
              <strong class="cell-mono">{{ d.ticket_no || `工单 #${d.ticket_id}` }}</strong>
              <a-tag v-if="isDispatchOverdue(d)" color="red" size="small">已超时</a-tag>
            </div>
            <div class="dispatch-tags">
              <PriorityTag :priority="d.ticket_priority ?? null" />
              <StatusTag :status="d.status" kind="dispatch" />
            </div>
          </div>

          <div class="dispatch-title">
            {{ d.ticket_title || `故障维修任务 #${d.id}` }}
          </div>

          <div v-if="d.point_code" class="dispatch-point">点位 {{ d.point_code }}</div>
          <div class="dispatch-sub">
            <span v-if="d.ticket_fault_type">{{ FAULT_TYPE_LABELS[d.ticket_fault_type] }}</span>
            <span v-if="d.point_name || d.point_code">
              · {{ d.point_name || d.point_code }}
            </span>
            <span v-if="d.region_name"> · {{ d.region_name }}</span>
          </div>

          <div class="dispatch-deadlines">
            <div :class="{ 'overdue-text': isAcceptOverdue(d) }">
              接单截止：{{ formatDateTime(d.accept_deadline_at) }}
              <span v-if="isAcceptOverdue(d)" style="margin-left: 6px">
                {{ formatOverdueDuration(d.accept_deadline_at) }}
              </span>
            </div>
            <div :class="{ 'overdue-text': isRepairOverdue(d) }">
              维修截止：{{ formatRepairDeadline(d.repair_deadline_at, d.ticket_status) }}
              <span
                v-if="isRepairOverdue(d)"
                style="margin-left: 6px"
              >
                {{ formatOverdueDuration(d.repair_deadline_at) }}
              </span>
            </div>
          </div>

          <p class="next-step">{{ d.status === 'PENDING_ACCEPT' ? '下一步：核对任务并接单' : d.status === 'ACCEPTED' ? '下一步：到场、安全检查与维修记录' : d.status === 'COMPLETED' ? '查看维修结果与工单进展' : '查看派工状态与历史记录' }}</p>
          <div class="dispatch-card-footer">
            <span class="cell-sub">派工单 #{{ d.id }} · {{ formatDateTime(d.dispatched_at) }}</span>
            <a-button type="primary" size="small" @click.stop="goDetail(d.id)">进入处置</a-button>
          </div>
        </a-card>
      </div>
    </div>
  </div>
</template>

<style scoped>
.page-sub { margin: 4px 0 0; color: var(--tomori-text-secondary); font-size: 13px; }
.workbench-tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 20px; }
.dispatch-card-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 360px), 1fr)); gap: 16px; }
.dispatch-card { cursor: pointer; transition: border-color 0.15s; }
.dispatch-card:hover { border-color: #94bfff; }
.dispatch-card.is-overdue-card { border-left: 3px solid var(--tomori-danger); }
.dispatch-card-top { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.dispatch-no-wrap, .dispatch-tags { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.dispatch-title { font-size: 16px; font-weight: 500; color: var(--tomori-text); margin-bottom: 6px; overflow-wrap: anywhere; }
.dispatch-point { color: #0e42d2; font-size: 13px; font-weight: 500; font-variant-numeric: tabular-nums; margin: 0 0 4px; overflow-wrap: anywhere; }
.dispatch-sub { font-size: 13px; color: var(--tomori-text-secondary); margin-bottom: 16px; overflow-wrap: anywhere; }
.dispatch-deadlines { font-size: 13px; color: var(--tomori-text-secondary); display: flex; flex-direction: column; gap: 6px; padding: 12px; background: var(--tomori-surface-muted); border-radius: 4px; font-variant-numeric: tabular-nums; }
.overdue-text { color: var(--tomori-danger); font-weight: 500; }
.next-step { font-size: 13px; color: var(--tomori-text-secondary); margin: 14px 0 0; line-height: 1.7; }
.dispatch-card-footer { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-top: auto; padding-top: 16px; }
.cell-mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.cell-sub { font-size: 12px; color: var(--tomori-text-muted); font-variant-numeric: tabular-nums; }
.empty-box { padding: 32px 16px; text-align: center; color: var(--tomori-text-muted); font-size: 14px; }
@media (max-width: 767px) { .dispatch-card-grid { grid-template-columns: 1fr; } .dispatch-card-footer button { min-height: 44px; } .workbench-tabs button { min-height: 44px; } }
</style>
