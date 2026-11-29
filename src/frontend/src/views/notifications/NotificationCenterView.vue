<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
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

const loading = ref(false)
const actingId = ref<number | null>(null)

async function loadMine(targetPage = minePage.value): Promise<void> {
  minePage.value = targetPage
  const mineRes = await listNotificationsApi({
    is_read: filterRead.value === 'unread' ? false : filterRead.value === 'read' ? true : undefined,
    event_type: filterEventType.value.trim() || undefined,
    page: minePage.value,
    page_size: minePageSize,
  })
  items.value = mineRes.items
  totalMine.value = mineRes.total
}

async function loadDeadLetters(targetPage = deadPage.value): Promise<void> {
  if (authStore.roleCode !== 'ADMIN') return
  deadPage.value = targetPage
  const dlRes = await listDeadLetterNotificationsApi({
    page: deadPage.value,
    page_size: deadPageSize,
  })
  deadLetters.value = dlRes.items
  totalDeadLetters.value = dlRes.total
}

async function load(): Promise<void> {
  loading.value = true
  try {
    await Promise.all([loadMine(minePage.value), loadDeadLetters(deadPage.value)])
  } catch {
    // 全局错误横幅已处理
  } finally {
    loading.value = false
  }
}

async function markRead(item: NotificationTaskOut): Promise<void> {
  actingId.value = item.id
  try {
    await markNotificationReadApi(item.id)
    ElMessage.success('已标为已读')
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
    ElMessage.success(`通知 #${item.id} 已重回 PENDING 队列`)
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
    ElMessage.success(`死信 #${item.id} 已人工确认`)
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
      <button type="button" class="tomori-btn" :disabled="loading" @click="load">刷新</button>
    </div>
    <div class="notification-tabs" role="group" aria-label="通知分类">
      <button type="button" :aria-pressed="activeTab === 'mine'" :class="{ 'is-active': activeTab === 'mine' }" @click="activeTab = 'mine'">我的通知 ({{ totalMine }})</button>
      <button v-if="authStore.roleCode === 'ADMIN'" type="button" :aria-pressed="activeTab === 'dead_letters'" :class="{ 'is-active': activeTab === 'dead_letters' }" @click="activeTab = 'dead_letters'">死信队列 ({{ totalDeadLetters }})</button>
    </div>
    <div v-if="activeTab === 'mine'" class="tomori-card filter-row">
      <div class="filter-field">
        <span class="filter-label">阅读状态</span>
        <el-select v-model="filterRead" :teleported="false" aria-label="阅读状态" @change="() => loadMine(1)">
          <el-option label="全部状态" value="all" /><el-option label="仅未读" value="unread" /><el-option label="仅已读" value="read" />
        </el-select>
      </div>
      <label class="filter-field filter-event"><span class="filter-label">事件类型</span><input v-model="filterEventType" class="tomori-input" placeholder="事件类型 (如 TICKET_DISPATCHED)" @keyup.enter="() => loadMine(1)" /></label>
      <button type="button" class="tomori-btn" :disabled="loading" @click="() => loadMine(1)">筛选</button>
    </div>
    <div v-else class="queue-note">派发达到重试上限的通知会进入死信队列。可以重试派发，或在核对后人工确认放弃。</div>
    <div v-if="loading" class="tomori-card empty-box">加载中...</div>
    <div v-else-if="activeTab === 'mine'" class="notif-list">
      <div v-if="items.length === 0" class="tomori-card empty-box">暂无站内通知</div>
      <article v-for="item in items" :key="item.id" class="tomori-card notif-card" :class="{ 'is-unread': !item.is_read }" :data-testid="`notification-row-${item.id}`">
        <div class="notif-head"><div class="notif-title"><el-tag size="small" :type="item.is_read ? 'info' : 'warning'">{{ item.is_read ? '已读' : '未读' }}</el-tag><h2>{{ item.title }}</h2></div><span class="hint-text">{{ formatDateTime(item.created_at) }}</span></div>
        <p class="notif-body">{{ item.body }}</p>
        <div class="notif-footer"><code class="event-type">{{ item.event_type }}</code><div class="notif-actions"><button v-if="!item.is_read" type="button" class="tomori-btn" :disabled="actingId === item.id" @click="markRead(item)">标记已读</button><button v-if="relatedTarget(item)" type="button" class="tomori-btn" @click="router.push(relatedTarget(item) as string)">{{ relatedLabel(item) }}</button></div></div>
      </article>
      <div v-if="totalMine > minePageSize" class="pagination-wrap"><el-pagination v-model:current-page="minePage" :page-size="minePageSize" :total="totalMine" layout="total, prev, pager, next" @current-change="(p: number) => loadMine(p)" /></div>
    </div>
    <div v-else class="notif-list">
      <div v-if="deadLetters.length === 0" class="tomori-card empty-box">暂无死信任务</div>
      <article v-for="dl in deadLetters" :key="dl.id" class="tomori-card notif-card" :data-testid="`notification-row-${dl.id}`">
        <div class="notif-head"><div class="notif-title"><el-tag size="small" type="danger">DEAD_LETTER</el-tag><h2>{{ dl.title }}</h2></div><span class="hint-text">{{ formatDateTime(dl.created_at) }}</span></div>
        <p class="notif-body">{{ dl.body }}</p>
        <p v-if="dl.last_error" class="last-error">最近错误：{{ dl.last_error }}</p>
        <div class="notif-footer"><div class="event-meta"><code class="event-type">{{ dl.event_type }}</code><span class="hint-text">尝试 {{ dl.attempt_count }}/{{ dl.max_attempts }}</span></div><div class="notif-actions"><button type="button" class="tomori-btn tomori-btn--primary" data-testid="notification-retry-btn" :disabled="actingId === dl.id" @click="handleRetry(dl)">重试派发</button><button type="button" class="tomori-btn" data-testid="notification-acknowledge-btn" :disabled="actingId === dl.id" @click="handleAcknowledge(dl)">人工确认放弃</button><button v-if="dl.related_ticket_id" type="button" class="tomori-btn" @click="router.push(`/tickets/${dl.related_ticket_id}`)">查看工单 #{{ dl.related_ticket_id }}</button></div></div>
      </article>
      <div v-if="totalDeadLetters > deadPageSize" class="pagination-wrap"><el-pagination v-model:current-page="deadPage" :page-size="deadPageSize" :total="totalDeadLetters" layout="total, prev, pager, next" @current-change="(p: number) => loadDeadLetters(p)" /></div>
    </div>
  </div>
</template>

<style scoped>
.notification-page { max-width: 1200px; }
.page-sub { margin: 4px 0 0; font-size: 13px; color: var(--tomori-text-secondary); }
.notification-tabs { display: flex; gap: 24px; border-bottom: 1px solid #c9cdd4; margin: 0 0 20px; }
.notification-tabs button { background: transparent; border: 0; border-bottom: 2px solid transparent; min-height: 44px; padding: 8px 0; font: inherit; color: var(--tomori-text-secondary); cursor: pointer; }
.notification-tabs button.is-active { border-bottom-color: #165dff; color: #0e42d2; font-weight: 500; }
.filter-row { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 16px; padding: 16px 20px; }
.filter-field { display: flex; flex-direction: column; gap: 6px; width: 180px; min-width: 0; }
.filter-event { width: 300px; }
.filter-label { color: var(--tomori-text-secondary); font-size: 13px; font-weight: 500; }
.notif-list { display: flex; flex-direction: column; gap: 12px; }
.notif-card { padding: 20px; margin-bottom: 0; }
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
.empty-box { padding: 32px 20px; text-align: center; color: var(--tomori-text-muted); }
@media (max-width: 560px) { .filter-row { padding: 16px; } .filter-field { width: 100%; } .notif-card { padding: 16px; } .notif-actions button { min-height: 44px; } .pagination-wrap { justify-content: flex-start; } }
</style>
