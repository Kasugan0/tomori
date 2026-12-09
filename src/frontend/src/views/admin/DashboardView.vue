<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import type { RouteLocationRaw } from 'vue-router'
import { Message } from '@arco-design/web-vue'
import { listDeadLetterNotificationsApi, listReworkOrdersApi, triggerSlaScanApi } from '@/api/operations'
import { listTicketsApi } from '@/api/tickets'
import PriorityTag from '@/components/PriorityTag.vue'
import StatusTag from '@/components/StatusTag.vue'
import { FAULT_TYPE_LABELS } from '@/shared/enums'
import { formatDateTime } from '@/shared/format'
import type { FaultTicketOut, SlaScanResponseOut } from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'

interface SummaryCard {
  key: string
  label: string
  value: number
  target: RouteLocationRaw
  hint: string
  group: 'urgent' | 'flow'
  tone: 'primary' | 'warning' | 'danger' | 'info' | 'success'
}

const bannerStore = useErrorBannerStore()
const loading = ref(true)
const loadFailed = ref(false)
let summaryRequest = 0
const slaScanning = ref(false)
const lastSlaScan = ref<SlaScanResponseOut | null>(null)
const recentTickets = ref<FaultTicketOut[]>([])
const counts = ref({
  pendingDispatch: 0,
  reworkPending: 0,
  inRepair: 0,
  pendingAcceptance: 0,
  manualReview: 0,
  slaOverdue: 0,
  closed: 0,
  deadLetters: 0,
})

const cards = computed<SummaryCard[]>(() => [
  { key: 'pending_dispatch', label: '待派工工单', value: counts.value.pendingDispatch + counts.value.reworkPending, target: '/dispatch', hint: `常规待派 ${counts.value.pendingDispatch} · 返修待派 ${counts.value.reworkPending}`, group: 'urgent', tone: 'warning' },
  { key: 'sla_overdue', label: '已超时工单', value: counts.value.slaOverdue, target: { path: '/tickets', query: { is_sla_overdue: 'true' } }, hint: '超过工单记录的维修或响应截止时间', group: 'urgent', tone: 'danger' },
  { key: 'manual_review', label: '人工复核中', value: counts.value.manualReview, target: { path: '/tickets', query: { status: 'MANUAL_REVIEW' } }, hint: '返修超阈值或维修升级转复核', group: 'urgent', tone: 'danger' },
  { key: 'in_repair', label: '维修中', value: counts.value.inRepair, target: { path: '/tickets', query: { status: 'IN_REPAIR' } }, hint: '已接单待完工', group: 'flow', tone: 'primary' },
  { key: 'pending_acceptance', label: '待验收', value: counts.value.pendingAcceptance, target: { path: '/tickets', query: { status: 'PENDING_ACCEPTANCE' } }, hint: '维修已提交待巡查验收', group: 'flow', tone: 'warning' },
  { key: 'closed', label: '已关闭', value: counts.value.closed, target: { path: '/tickets', query: { status: 'CLOSED' } }, hint: '验收闭环完成', group: 'flow', tone: 'success' },
  { key: 'dead_letters', label: '通知死信', value: counts.value.deadLetters, target: { path: '/notifications', query: { tab: 'dead-letters' } }, hint: '需重试或人工确认', group: 'flow', tone: 'info' },
])

const urgentCards = computed(() => cards.value.filter((card) => card.group === 'urgent'))
const flowCards = computed(() => cards.value.filter((card) => card.group === 'flow'))
function deadlineText(ticket: FaultTicketOut): string {
  if (ticket.repair_deadline_at) return formatDateTime(ticket.repair_deadline_at)
  return ticket.status === 'AI_CANDIDATE_PENDING' ? '待确认后计算' : '—'
}

async function loadSummary(): Promise<void> {
  const request = ++summaryRequest
  loading.value = true
  loadFailed.value = false
  try {
    const [pendingDispatch, reworkPending, inRepair, pendingAcceptance, manualReview, slaOverdue, closed, deadLetters, recentRes] = await Promise.all([
      listTicketsApi({ status: 'PENDING_DISPATCH', page: 1, page_size: 1 }, true),
      listReworkOrdersApi({ status: 'PENDING_DISPATCH', page: 1, page_size: 1 }, true),
      listTicketsApi({ status: 'IN_REPAIR', page: 1, page_size: 1 }, true),
      listTicketsApi({ status: 'PENDING_ACCEPTANCE', page: 1, page_size: 1 }, true),
      listTicketsApi({ status: 'MANUAL_REVIEW', page: 1, page_size: 1 }, true),
      listTicketsApi({ is_sla_overdue: true, page: 1, page_size: 1 }, true),
      listTicketsApi({ status: 'CLOSED', page: 1, page_size: 1 }, true),
      listDeadLetterNotificationsApi({ page: 1, page_size: 1 }, true),
      listTicketsApi({ page: 1, page_size: 6 }, true),
    ])
    if (request !== summaryRequest) return
    counts.value = {
      pendingDispatch: pendingDispatch.total,
      reworkPending: reworkPending.total,
      inRepair: inRepair.total,
      pendingAcceptance: pendingAcceptance.total,
      manualReview: manualReview.total,
      slaOverdue: slaOverdue.total,
      closed: closed.total,
      deadLetters: deadLetters.total,
    }
    recentTickets.value = recentRes.items
  } catch {
    if (request === summaryRequest) loadFailed.value = true
  } finally {
    if (request === summaryRequest) loading.value = false
  }
}

async function handleSlaScan(): Promise<void> {
  slaScanning.value = true
  try {
    const res = await triggerSlaScanApi()
    lastSlaScan.value = res
    Message.success(`SLA 扫描完成：标记超时 ${res.marked_overdue} 条，超时回收 ${res.timeout_reassigned} 条，新增通知 ${res.notifications_created} 条`)
    await loadSummary()
  } catch {
    // 全局错误横幅已在响应拦截器呈现
  } finally {
    slaScanning.value = false
  }
}

onMounted(() => { bannerStore.clear(); void loadSummary() })
</script>

<template>
  <div class="dashboard-page">
    <header class="tomori-page-header">
      <div>
        <h1 class="tomori-page-title">运维管理汇总看板</h1>
        <p class="page-sub">查看待派工、超时与人工复核情况，进入对应队列处置。</p>
      </div>
      <div class="header-actions">
        <router-link v-slot="{ navigate }" to="/dispatch" custom><a-button type="primary" @click="navigate">进入派工调度台</a-button></router-link>
        <a-button data-testid="sla-scan-trigger-btn" :loading="slaScanning" :disabled="slaScanning" @click="handleSlaScan">
          {{ slaScanning ? '扫描中…' : '执行超时扫描' }}
        </a-button>
        <a-button :loading="loading" :disabled="loading" @click="loadSummary">{{ loading ? '刷新中…' : '刷新' }}</a-button>
      </div>
    </header>

    <a-alert
      v-if="lastSlaScan"
      type="info"
      closable
      show-icon
      class="scan-alert"
      :title="`超时扫描已完成：标记超时 ${lastSlaScan.marked_overdue} 条，接单超时回收 ${lastSlaScan.timeout_reassigned} 条，新增通知 ${lastSlaScan.notifications_created} 条`"
      @close="lastSlaScan = null"
    />

    <p v-if="loadFailed" role="alert">看板数据加载失败，请刷新重试。</p>
    <p v-else-if="loading">看板数据加载中…</p>
    <template v-else>
      <section aria-labelledby="urgent-heading" class="summary-block">
        <div class="block-head">
          <h2 id="urgent-heading">优先处置</h2>
          <span>需要派单、跟进超时或人工复核</span>
        </div>
        <div class="urgent-grid">
          <router-link v-for="card in urgentCards" :key="card.key" :to="card.target" class="summary-card is-urgent" :class="`tone-${card.tone}`" :data-testid="`dashboard-summary-card-${card.key}`">
            <a-card class="summary-card-inner" :bordered="false">
              <div class="summary-head">
                <span class="summary-label">{{ card.label }}</span>
                <span class="summary-go">查看</span>
              </div>
              <div class="summary-value">{{ card.value }}</div>
              <div class="summary-hint">{{ card.hint }}</div>
            </a-card>
          </router-link>
        </div>
      </section>

      <section aria-labelledby="flow-heading" class="summary-block">
        <div class="block-head">
          <h2 id="flow-heading">在途与归档</h2>
          <span>现场处理、验收闭环与站内通知状态</span>
        </div>
        <div class="flow-grid">
          <router-link v-for="card in flowCards" :key="card.key" :to="card.target" class="summary-card" :class="`tone-${card.tone}`" :data-testid="`dashboard-summary-card-${card.key}`">
            <a-card class="summary-card-inner" :bordered="false">
              <div class="summary-head">
                <span class="summary-label">{{ card.label }}</span>
                <span class="summary-go">查看</span>
              </div>
              <div class="summary-value is-compact">{{ card.value }}</div>
              <div class="summary-hint">{{ card.hint }}</div>
            </a-card>
          </router-link>
        </div>
      </section>

      <a-card class="recent-panel">
        <div class="panel-head">
          <div>
            <h2>近期工单动态</h2>
            <p>按最新创建顺序显示最近 6 张工单。</p>
          </div>
          <router-link to="/tickets" class="panel-link">查看全部工单</router-link>
        </div>
        <a-table :data="recentTickets" :loading="loading" :pagination="false" row-key="id" size="medium" :scroll="{ x: 840 }">
          <template #columns>
            <a-table-column title="工单与故障">
              <template #cell="{ record }">
                <div class="primary-cell">
                  <router-link :to="`/tickets/${record.id}`" class="ticket-link">{{ record.ticket_no }}</router-link>
                  <div class="ticket-title">{{ record.title }}</div>
                  <div class="ticket-meta">{{ FAULT_TYPE_LABELS[(record as FaultTicketOut).fault_type] || record.fault_type }}</div>
                </div>
              </template>
            </a-table-column>
            <a-table-column title="优先级"><template #cell="{ record }"><PriorityTag :priority="record.priority" /></template></a-table-column>
            <a-table-column title="当前状态"><template #cell="{ record }"><div class="status-cell"><StatusTag :status="record.status" kind="ticket" /><a-tag v-if="record.is_sla_overdue" color="red" size="small">已超时</a-tag></div></template></a-table-column>
            <a-table-column title="维修截止时间"><template #cell="{ record }">{{ deadlineText(record as FaultTicketOut) }}</template></a-table-column>
            <a-table-column title="创建时间"><template #cell="{ record }">{{ formatDateTime(record.created_at) }}</template></a-table-column>
          </template>
          <template #empty>暂无工单记录。</template>
        </a-table>
      </a-card>
    </template>

    <details class="tomori-card rule-notes">
      <summary>时限与闭环规则说明</summary>
      <ul>
        <li>默认时限基线参考郑州市政府令第 152 号 48 小时要求；新建或确认工单按当时生效的时限规则计算维修截止时间，P1—P4 全部适用。</li>
        <li>维修截止时间自巡查确认或人工建单时记录，调整优先级和改派不会顺延已记录的维修截止时间。</li>
        <li>响应截止时间未单独配置时显示为「—」。本页超时扫描会标记逾期、回收超时未接派单，不会自动关闭工单。超期候选单由后台另行定期清理。</li>
      </ul>
    </details>
  </div>
</template>

<style scoped>
.dashboard-page { min-width: 0; }
.page-sub, .panel-head p { margin: 4px 0 0; color: var(--tomori-text-secondary); font-size: 13px; }
.header-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.link-btn { text-decoration: none; }
.scan-alert { margin-bottom: 16px; }
.summary-block { margin-bottom: 20px; }
.block-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.block-head h2, .panel-head h2 { margin: 0; font-size: 16px; font-weight: 600; }
.block-head span { font-size: 12px; color: var(--tomori-text-muted); }
.urgent-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.flow-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
.summary-card {
  display: block;
  text-decoration: none;
  color: inherit;
  background: var(--tomori-surface);
  border: 1px solid var(--tomori-border);
  border-radius: 8px;
  overflow: hidden;
  transition: border-color 0.15s, background-color 0.15s;
}
.summary-card:hover { border-color: #94bfff; background: #fafcff; }
.summary-card.is-urgent { border-top: 3px solid #165dff; }
.summary-card.is-urgent.tone-warning { border-top-color: #d25f00; }
.summary-card.is-urgent.tone-danger { border-top-color: var(--tomori-danger); }
.summary-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.summary-label { font-size: 13px; font-weight: 500; color: var(--tomori-text-secondary); }
.summary-go { font-size: 12px; color: #0e42d2; font-weight: 500; }
.summary-value { font-size: 30px; font-weight: 600; line-height: 1.2; margin: 10px 0 6px; font-variant-numeric: tabular-nums; }
.summary-value.is-compact { font-size: 24px; }
.summary-hint { font-size: 12px; color: var(--tomori-text-muted); line-height: 1.5; }
.recent-panel :deep(.arco-card-body) { padding: 18px 20px; }
.panel-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 14px; }
.panel-link { color: #0e42d2; font-size: 13px; font-weight: 500; text-decoration: none; white-space: nowrap; }
.panel-link:hover { text-decoration: underline; }
.empty-state { padding: 24px 0; color: var(--tomori-text-muted); font-size: 13px; }
.table-wrap { overflow-x: auto; }
.recent-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.recent-table th, .recent-table td { padding: 12px 10px; border-bottom: 1px solid var(--tomori-border); text-align: left; vertical-align: top; }
.recent-table th { background: var(--tomori-surface-muted); font-weight: 500; color: var(--tomori-text-secondary); white-space: nowrap; }
.primary-cell { min-width: 220px; max-width: 420px; }
.ticket-link { color: #0e42d2; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-weight: 600; text-decoration: none; }
.ticket-link:hover { text-decoration: underline; }
.ticket-title { margin-top: 3px; color: var(--tomori-text); font-weight: 500; overflow-wrap: anywhere; }
.ticket-meta { margin-top: 2px; font-size: 12px; color: var(--tomori-text-muted); }
.status-cell { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.overdue-pill { display: inline-block; padding: 1px 7px; border-radius: 4px; background: #ffece8; color: var(--tomori-danger); font-size: 12px; font-weight: 600; }
.rule-notes { margin-bottom: 0; color: var(--tomori-text-secondary); font-size: 13px; }
.rule-notes summary { cursor: pointer; font-weight: 500; color: var(--tomori-text); }
.rule-notes ul { margin: 10px 0 0; padding-left: 20px; line-height: 1.8; }
@media (max-width: 1100px) { .flow-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 767px) {
  .urgent-grid, .flow-grid { grid-template-columns: 1fr; }
  .recent-panel :deep(.arco-card-body) { padding: 16px; }
  .panel-head { flex-direction: column; }
}
</style>
