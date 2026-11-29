<script setup lang="ts">
import '@/styles/admin.css'
import { onMounted, ref } from 'vue'
import { listAuditLogsApi } from '@/api/operations'
import { formatDateTime } from '@/shared/format'
import type { AuditLogOut } from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'

const bannerStore = useErrorBannerStore()
const metadataStore = useMetadataStore()

const logs = ref<AuditLogOut[]>([])
const total = ref(0)
const loading = ref(false)
const pageSize = 30

const detailDialogVisible = ref(false)
const activeLog = ref<AuditLogOut | null>(null)

const filters = ref<{
  actor_account_id: number | undefined
  action: string
  resource_type: string
  ticket_id: string | number
  response_status: string | number
  page: number
}>({
  actor_account_id: undefined,
  action: '',
  resource_type: '',
  ticket_id: '',
  response_status: '',
  page: 1,
})

async function load(targetPage = filters.value.page): Promise<void> {
  filters.value.page = targetPage
  loading.value = true
  try {
    const ticketId = String(filters.value.ticket_id ?? '').trim()
    const responseStatus = String(filters.value.response_status ?? '').trim()
    const ticketIdNum = ticketId ? Number(ticketId) : undefined
    const statusNum = responseStatus ? Number(responseStatus) : undefined

    const res = await listAuditLogsApi({
      actor_account_id: filters.value.actor_account_id,
      action: filters.value.action.trim() || undefined,
      resource_type: filters.value.resource_type.trim() || undefined,
      ticket_id: ticketIdNum !== undefined && !Number.isNaN(ticketIdNum) ? ticketIdNum : undefined,
      response_status: statusNum !== undefined && !Number.isNaN(statusNum) ? statusNum : undefined,
      page: filters.value.page,
      page_size: pageSize,
    })
    logs.value = res.items
    total.value = res.total
  } catch {
    // 全局错误横幅已处理
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  void load(1)
}

function handleReset(): void {
  filters.value = {
    actor_account_id: undefined,
    action: '',
    resource_type: '',
    ticket_id: '',
    response_status: '',
    page: 1,
  }
  void load(1)
}

function openDetail(log: AuditLogOut): void {
  activeLog.value = log
  detailDialogVisible.value = true
}

onMounted(async () => {
  bannerStore.clear()
  try {
    await Promise.all([metadataStore.loadAccounts(), load(1)])
  } catch {
    // 全局错误横幅已处理
  }
})
</script>

<template>
  <div class="admin-page admin-page--audit">
    <header class="admin-page-header">
      <div class="admin-heading">
        <h2 class="tomori-page-title">操作审计日志（只读）</h2>
        <p class="admin-page-description">按操作人、业务动作与请求状态追溯操作记录，查看请求载荷和业务快照。</p>
      </div>
      <button type="button" class="tomori-btn" :disabled="loading" @click="load()">刷新</button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="audit-filter-title">
      <div class="admin-section-heading">
        <h3 id="audit-filter-title">检索操作记录</h3>
        <p class="admin-section-hint">可组合操作人、动作、资源及请求结果筛选。</p>
      </div>
      <div class="filter-row">
        <div class="filter-field">
          <label id="audit-actor-filter-label" class="filter-label">操作人</label>
          <el-select
            v-model="filters.actor_account_id"
            clearable
            filterable
            :teleported="false"
            placeholder="全部操作人"
            aria-label="操作人"
          >
            <el-option
              v-for="acc in metadataStore.accounts"
              :key="acc.id"
              :label="`${acc.full_name} (${acc.username})`"
              :value="acc.id"
            />
          </el-select>
        </div>
        <div class="filter-field filter-field--wide">
          <label class="filter-label" for="audit-action">业务动作</label>
          <input
            id="audit-action"
            v-model="filters.action"
            class="tomori-input"
            placeholder="动作 (如 TICKET_DISPATCHED)"
            @keyup.enter="handleSearch"
          />
        </div>
        <div class="filter-field filter-field--compact">
          <label class="filter-label" for="audit-resource">资源类型</label>
          <input
            id="audit-resource"
            v-model="filters.resource_type"
            class="tomori-input"
            placeholder="资源类型"
            @keyup.enter="handleSearch"
          />
        </div>
        <div class="filter-field filter-field--compact">
          <label class="filter-label" for="audit-ticket">工单 ID</label>
          <input
            id="audit-ticket"
            v-model="filters.ticket_id"
            type="number"
            class="tomori-input"
            placeholder="工单 ID"
            @keyup.enter="handleSearch"
          />
        </div>
        <div class="filter-field filter-field--compact">
          <label class="filter-label" for="audit-status">HTTP 状态</label>
          <input
            id="audit-status"
            v-model="filters.response_status"
            type="number"
            class="tomori-input"
            placeholder="HTTP 状态"
            @keyup.enter="handleSearch"
          />
        </div>
        <div class="filter-actions">
          <button type="button" class="tomori-btn tomori-btn--primary" :disabled="loading" @click="handleSearch">筛选</button>
          <button type="button" class="tomori-btn" @click="handleReset">重置</button>
        </div>
      </div>
    </section>

    <section class="admin-panel admin-results" aria-labelledby="audit-results-title" :aria-busy="loading">
      <div class="admin-result-header">
        <div class="admin-result-heading">
          <h3 id="audit-results-title">审计记录</h3>
          <p>日志只读；通过快照核对请求内容与业务数据。</p>
        </div>
        <span v-if="!loading" class="admin-result-total">共 <strong>{{ total }}</strong> 条记录</span>
      </div>
      <div class="admin-table-scroll" role="region" aria-label="操作审计日志，可横向滚动查看请求编号与快照入口" tabindex="0" data-testid="audit-log-table">
        <table class="data-table">
          <thead>
            <tr>
              <th scope="col">时间</th>
              <th scope="col">操作人</th>
              <th scope="col">动作</th>
              <th scope="col">资源 / 工单</th>
              <th scope="col">HTTP / 错误码</th>
              <th scope="col">request_id</th>
              <th scope="col">幂等键</th>
              <th scope="col">明细</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td colspan="8" class="admin-table-state" role="status">正在加载审计记录…</td>
            </tr>
            <tr v-else-if="logs.length === 0">
              <td colspan="8" class="admin-table-state"><strong>暂无审计记录</strong><p>调整筛选条件后重试。</p></td>
            </tr>
            <tr v-for="(log, idx) in logs" v-else :key="log.id" :data-testid="`audit-log-row-${idx}`">
              <td class="timestamp">{{ formatDateTime(log.created_at) }}</td>
              <td>
                <div class="cell-stack">
                  <span>{{ log.actor_username || '匿名' }}</span>
                  <span class="cell-secondary">{{ log.actor_role_code || '-' }}</span>
                </div>
              </td>
              <td><code>{{ log.action }}</code></td>
              <td>
                <div class="cell-stack">
                  <span>{{ log.resource_type }} #{{ log.resource_id || '-' }}</span>
                  <router-link
                    v-if="log.ticket_id"
                    :to="`/tickets/${log.ticket_id}`"
                    class="admin-ticket-link"
                  >
                    [工单#{{ log.ticket_id }}]
                  </router-link>
                </div>
              </td>
              <td>
                <div class="cell-stack">
                  <span><el-tag size="small" :type="log.response_status < 400 ? 'success' : 'danger'">{{ log.response_status }}</el-tag></span>
                  <code v-if="log.error_code" class="cell-secondary">{{ log.error_code }}</code>
                </div>
              </td>
              <td><code>{{ log.request_id }}</code></td>
              <td><code>{{ log.idempotency_key || '—' }}</code></td>
              <td>
                <button type="button" class="tomori-btn admin-row-action" @click="openDetail(log)">快照</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <el-pagination
          v-model:current-page="filters.page"
          :page-size="pageSize"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="(p: number) => load(p)"
        />
      </div>
    </section>

    <el-dialog v-model="detailDialogVisible" title="审计记录明细（只读）" width="760px" :teleported="false">
      <div v-if="activeLog" class="admin-audit-detail">
        <dl class="admin-audit-context">
          <dt>请求方法</dt>
          <dd>{{ activeLog.method }}</dd>
          <dt>请求路径</dt>
          <dd><code>{{ activeLog.path }}</code></dd>
          <dt>客户端 IP</dt>
          <dd class="numeric">{{ activeLog.client_ip || '—' }}</dd>
        </dl>
        <section aria-labelledby="audit-request-title">
          <h3 id="audit-request-title" class="admin-snapshot-heading">请求载荷 (request_payload)</h3>
          <pre class="json-pre" tabindex="0" role="region" aria-label="请求载荷 JSON，可滚动查看">{{ JSON.stringify(activeLog.request_payload, null, 2) || 'null' }}</pre>
        </section>
        <section aria-labelledby="audit-snapshot-title">
          <h3 id="audit-snapshot-title" class="admin-snapshot-heading">业务快照 (business_snapshot_json)</h3>
          <pre class="json-pre" tabindex="0" role="region" aria-label="业务快照 JSON，可滚动查看">{{ JSON.stringify(activeLog.business_snapshot_json, null, 2) || 'null' }}</pre>
        </section>
      </div>
      <template #footer>
        <button type="button" class="tomori-btn" @click="detailDialogVisible = false">关闭</button>
      </template>
    </el-dialog>
  </div>
</template>
