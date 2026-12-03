<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Message } from '@arco-design/web-vue'
import {
  acknowledgeNotificationApi,
  listDeadLetterNotificationsApi,
  listNotificationsApi,
  markNotificationReadApi,
  retryNotificationApi,
} from '@/api/operations'
import { isApiError } from '@/shared/api'
import { formatDateTime } from '@/shared/format'
import type { NotificationTaskOut } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const bannerStore = useErrorBannerStore()

const activeTab = ref<'mine' | 'dead_letters'>('mine')
const tabsElement = ref<HTMLElement | null>(null)

function handleTabKey(event: KeyboardEvent): void {
  const tabs: Array<'mine' | 'dead_letters'> = authStore.roleCode === 'ADMIN' ? ['mine', 'dead_letters'] : ['mine']
  const index = tabs.indexOf(activeTab.value)
  let next: number
  if (event.key === 'ArrowRight') next = (index + 1) % tabs.length
  else if (event.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = tabs.length - 1
  else return
  event.preventDefault()
  activeTab.value = tabs[next]
  void nextTick(() => tabsElement.value?.querySelector<HTMLElement>(`[data-tab="${activeTab.value}"]`)?.focus())
}
const items = ref<NotificationTaskOut[]>([])
const totalMine = ref(0)
const minePage = ref(1)
const minePageSize = 30
const filterRead = ref<'all' | 'unread' | 'read'>('all')
const filterEventType = ref('')

const deadLetters = ref<NotificationTaskOut[]>([])
const totalDeadLetters = ref(0)
const deadPage = ref(1)
const deadPageSize = 30

const mineLoading = ref(false)
const deadLoading = ref(false)
const loading = computed(() => mineLoading.value || deadLoading.value)
const actingId = ref<number | null>(null)

let mineSequence = 0
let deadSequence = 0

async function loadMine(targetPage = minePage.value): Promise<void> {
  const sequence = ++mineSequence
  mineLoading.value = true
  minePage.value = targetPage
  const params = {
    is_read: filterRead.value === 'unread' ? false : filterRead.value === 'read' ? true : undefined,
    event_type: filterEventType.value.trim() || undefined,
    page: targetPage,
    page_size: minePageSize,
  }
  try {
    while (true) {
      const mineRes = await listNotificationsApi(params, true)
      if (sequence !== mineSequence) return
      const lastPage = Math.max(1, Math.ceil(mineRes.total / minePageSize))
      if (params.page > lastPage) {
        params.page = lastPage
        minePage.value = lastPage
        continue
      }
      items.value = mineRes.items
      totalMine.value = mineRes.total
      return
    }
  } catch (err: unknown) {
    if (sequence === mineSequence && isApiError(err) && err.httpStatus !== 401) bannerStore.showFromApiError(err)
  } finally {
    if (sequence === mineSequence) mineLoading.value = false
  }
}

async function loadDeadLetters(targetPage = deadPage.value): Promise<void> {
  if (authStore.roleCode !== 'ADMIN') return
  const sequence = ++deadSequence
  deadLoading.value = true
  deadPage.value = targetPage
  const params = { page: targetPage, page_size: deadPageSize }
  try {
    while (true) {
      const dlRes = await listDeadLetterNotificationsApi(params, true)
      if (sequence !== deadSequence) return
      const lastPage = Math.max(1, Math.ceil(dlRes.total / deadPageSize))
      if (params.page > lastPage) {
        params.page = lastPage
        deadPage.value = lastPage
        continue
      }
      deadLetters.value = dlRes.items
      totalDeadLetters.value = dlRes.total
      return
    }
  } catch (err: unknown) {
    if (sequence === deadSequence && isApiError(err) && err.httpStatus !== 401) bannerStore.showFromApiError(err)
  } finally {
    if (sequence === deadSequence) deadLoading.value = false
  }
}

async function load(): Promise<void> {
  await Promise.all([loadMine(minePage.value), loadDeadLetters(deadPage.value)])
}

async function markRead(item: NotificationTaskOut): Promise<void> {
  actingId.value = item.id
  try {
    await markNotificationReadApi(item.id)
    Message.success('已标为已读')
    await loadMine(minePage.value)
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    actingId.value = null
  }
}

async function handleRetry(item: NotificationTaskOut): Promise<void> {
  actingId.value = item.id
  try {
    await retryNotificationApi(item.id)
    Message.success(`通知 #${item.id} 已重回 PENDING 队列`)
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    actingId.value = null
  }
}

// TECHNICIAN 无 /tickets/:id 路由权限（router meta.roles），其工单关联通知
// 应跳到自己可访问的派工详情 / 待办；ADMIN/INSPECTOR 仍跳工单详情。
function relatedTarget(item: NotificationTaskOut): string | null {
  if (authStore.roleCode === 'TECHNICIAN') {
    return item.related_dispatch_id ? `/repairs/${item.related_dispatch_id}` : '/repairs'
  }
  return item.related_ticket_id ? `/tickets/${item.related_ticket_id}` : null
}

function relatedLabel(item: NotificationTaskOut): string {
  if (authStore.roleCode === 'TECHNICIAN') {
    return item.related_dispatch_id ? `查看派工 #${item.related_dispatch_id}` : '查看我的待办'
  }
  return `查看工单 #${item.related_ticket_id}`
}

async function handleAcknowledge(item: NotificationTaskOut): Promise<void> {
  actingId.value = item.id
  try {
    await acknowledgeNotificationApi(item.id)
    Message.success(`死信 #${item.id} 已人工确认`)
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    actingId.value = null
  }
}

onMounted(() => {
  bannerStore.clear()
  if (authStore.roleCode === 'ADMIN' && route.query.tab === 'dead-letters') {
    activeTab.value = 'dead_letters'
  }
  void load()
})
</script>

<template>
  <div class="notification-page">
    <div class="tomori-page-header">
      <div><h1 class="tomori-page-title">站内通知中心</h1><p class="page-sub">查看与任务相关的消息，跟进工单与派发结果。</p></div>
      <a-button :loading="loading" :disabled="loading" @click="load">刷新</a-button>
    </div>
    <div ref="tabsElement" class="notification-tabs" role="tablist" aria-label="通知分类" @keydown="handleTabKey">
      <a-button id="notification-tab-mine" data-tab="mine" role="tab" aria-controls="notification-panel" :aria-selected="activeTab === 'mine'" :tabindex="activeTab === 'mine' ? 0 : -1" :type="activeTab === 'mine' ? 'primary' : 'text'" @click="activeTab = 'mine'">我的通知 ({{ totalMine }})</a-button>
      <a-button v-if="authStore.roleCode === 'ADMIN'" id="notification-tab-dead_letters" data-tab="dead_letters" role="tab" aria-controls="notification-panel" :aria-selected="activeTab === 'dead_letters'" :tabindex="activeTab === 'dead_letters' ? 0 : -1" :type="activeTab === 'dead_letters' ? 'primary' : 'text'" @click="activeTab = 'dead_letters'">死信队列 ({{ totalDeadLetters }})</a-button>
    </div>
    <div id="notification-panel" role="tabpanel" :aria-labelledby="`notification-tab-${activeTab}`">
    <a-card v-if="activeTab === 'mine'" class="filter-card"><div class="filter-row">
      <label class="filter-field">
        <span class="filter-label">阅读状态</span>
        <a-select v-model="filterRead" @change="() => loadMine(1)">
          <a-option value="all">全部状态</a-option><a-option value="unread">仅未读</a-option><a-option value="read">仅已读</a-option>
        </a-select>
      </label>
      <label class="filter-field filter-event"><span class="filter-label">事件类型</span><a-input v-model="filterEventType" placeholder="事件类型 (如 TICKET_DISPATCHED)" @press-enter="() => loadMine(1)" /></label>
      <a-button :disabled="loading" @click="() => loadMine(1)">筛选</a-button>
    </div></a-card>
    <div v-else class="queue-note">派发达到重试上限的通知会进入死信队列。可以重试派发，或在核对后人工确认放弃。</div>
    <a-card v-if="loading" class="empty-box">加载中...</a-card>
    <div v-else-if="activeTab === 'mine'" class="notif-list">
      <a-card v-if="items.length === 0" class="empty-box">暂无站内通知</a-card>
      <a-card v-for="item in items" :key="item.id" class="notif-card" :class="{ 'is-unread': !item.is_read }" :data-testid="`notification-row-${item.id}`">
        <div class="notif-head"><div class="notif-title"><a-tag size="small" :color="item.is_read ? 'gray' : 'orange'">{{ item.is_read ? '已读' : '未读' }}</a-tag><h2>{{ item.title }}</h2></div><span class="hint-text">{{ formatDateTime(item.created_at) }}</span></div>
        <p class="notif-body">{{ item.body }}</p>
        <div class="notif-footer"><code class="event-type">{{ item.event_type }}</code><div class="notif-actions"><a-button v-if="!item.is_read" :loading="actingId === item.id" :disabled="actingId === item.id" @click="markRead(item)">标记已读</a-button><a-button v-if="relatedTarget(item)" @click="router.push(relatedTarget(item) as string)">{{ relatedLabel(item) }}</a-button></div></div>
      </a-card>
      <div v-if="totalMine > minePageSize" class="pagination-wrap"><a-pagination v-model:current="minePage" :page-size="minePageSize" :total="totalMine" show-total @change="(p: number) => loadMine(p)" /></div>
    </div>
    <div v-else class="notif-list">
      <a-card v-if="deadLetters.length === 0" class="empty-box">暂无死信任务</a-card>
      <a-card v-for="dl in deadLetters" :key="dl.id" class="notif-card" :data-testid="`notification-row-${dl.id}`">
        <div class="notif-head"><div class="notif-title"><a-tag size="small" color="red">DEAD_LETTER</a-tag><h2>{{ dl.title }}</h2></div><span class="hint-text">{{ formatDateTime(dl.created_at) }}</span></div>
        <p class="notif-body">{{ dl.body }}</p>
        <p v-if="dl.last_error" class="last-error">最近错误：{{ dl.last_error }}</p>
        <div class="notif-footer"><div class="event-meta"><code class="event-type">{{ dl.event_type }}</code><span class="hint-text">尝试 {{ dl.attempt_count }}/{{ dl.max_attempts }}</span></div><div class="notif-actions"><a-button type="primary" data-testid="notification-retry-btn" :disabled="actingId === dl.id" @click="handleRetry(dl)">重试派发</a-button><a-button data-testid="notification-acknowledge-btn" :disabled="actingId === dl.id" @click="handleAcknowledge(dl)">人工确认放弃</a-button><a-button v-if="dl.related_ticket_id" @click="router.push(`/tickets/${dl.related_ticket_id}`)">查看工单 #{{ dl.related_ticket_id }}</a-button></div></div>
      </a-card>
      <div v-if="totalDeadLetters > deadPageSize" class="pagination-wrap"><a-pagination v-model:current="deadPage" :page-size="deadPageSize" :total="totalDeadLetters" show-total @change="(p: number) => loadDeadLetters(p)" /></div>
    </div>
    </div>
  </div>
</template>

<style scoped>
.notification-page { min-width: 0; }
.filter-card { margin-bottom: 16px; }
.filter-card :deep(.arco-card-body) { padding: 16px 20px; }
.page-sub { margin: 4px 0 0; font-size: 13px; color: var(--tomori-text-secondary); }
.notification-tabs { display: flex; gap: 8px; margin: 0 0 20px; }
.filter-row { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 16px; }
.filter-field { display: flex; flex-direction: column; gap: 6px; width: 180px; min-width: 0; }
.filter-event { width: 300px; }
.filter-label { color: var(--tomori-text-secondary); font-size: 13px; font-weight: 500; }
.notif-list { display: flex; flex-direction: column; gap: 12px; }
.notif-card { margin-bottom: 0; }
.notif-card :deep(.arco-card-body) { padding: 20px; }
.notif-card.is-unread { border-left: 3px solid #165dff; }
.notif-head { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 8px; }
.notif-title { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
.notif-title h2 { margin: 0; font-size: 16px; font-weight: 500; overflow-wrap: anywhere; }
.notif-body { margin: 12px 0 16px; font-size: 14px; line-height: 1.8; white-space: pre-wrap; overflow-wrap: anywhere; }
.notif-footer { display: flex; justify-content: space-between; gap: 12px; align-items: center; flex-wrap: wrap; padding-top: 12px; border-top: 1px solid var(--tomori-border); }
.notif-actions, .event-meta { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.event-type { font-size: 12px; color: var(--tomori-text-muted); overflow-wrap: anywhere; }
.hint-text { font-size: 12px; color: var(--tomori-text-muted); font-variant-numeric: tabular-nums; }
.last-error { margin: 12px 0; padding: 10px 12px; border-radius: 4px; background: #ffece8; color: var(--tomori-danger); font-size: 13px; overflow-wrap: anywhere; }
.queue-note { color: var(--tomori-text-secondary); font-size: 13px; line-height: 1.7; margin: 0 0 16px; }
.pagination-wrap { display: flex; justify-content: flex-end; overflow-x: auto; margin-top: 4px; }
.empty-box { text-align: center; color: var(--tomori-text-muted); }
.empty-box :deep(.arco-card-body) { padding: 32px 20px; }
@media (max-width: 560px) { .filter-card :deep(.arco-card-body) { padding: 16px; } .filter-field { width: 100%; } .notif-card :deep(.arco-card-body) { padding: 16px; } .notif-actions button { min-height: 44px; } .pagination-wrap { justify-content: flex-start; } }
</style>
