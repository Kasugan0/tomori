<script setup lang="ts">
import '@/styles/admin.css'
import { onMounted, ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { listAuditLogsApi } from '@/api/operations'
import { isApiError } from '@/shared/api'
import { AUDIT_ACTION_LABELS, AUDIT_RESOURCE_TYPE_LABELS, ROLE_LABELS } from '@/shared/enums'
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
  ticket_id: string
  response_status: string
  page: number
}>({
  actor_account_id: undefined,
  action: '',
  resource_type: '',
  ticket_id: '',
  response_status: '',
  page: 1,
})

let loadSequence = 0

async function load(targetPage = filters.value.page): Promise<void> {
  filters.value.page = targetPage
  const sequence = ++loadSequence
  loading.value = true
  try {
    const ticketId = String(filters.value.ticket_id ?? '').trim()
    const responseStatus = String(filters.value.response_status ?? '').trim()
    const ticketIdNum = ticketId ? Number(ticketId) : undefined
    const statusNum = responseStatus ? Number(responseStatus) : undefined

    const params = {
      actor_account_id: filters.value.actor_account_id,
      action: filters.value.action.trim() || undefined,
      resource_type: filters.value.resource_type.trim() || undefined,
      ticket_id: ticketIdNum !== undefined && !Number.isNaN(ticketIdNum) ? ticketIdNum : undefined,
      response_status: statusNum !== undefined && !Number.isNaN(statusNum) ? statusNum : undefined,
      page: targetPage,
      page_size: pageSize,
    }
    while (true) {
      const res = await listAuditLogsApi(params, true)
      if (sequence !== loadSequence) return
      const lastPage = Math.max(1, Math.ceil(res.total / params.page_size))
      if (params.page > lastPage) {
        params.page = lastPage
        filters.value.page = lastPage
        continue
      }
      logs.value = res.items
      total.value = res.total
      break
    }
  } catch (err: unknown) {
    if (sequence === loadSequence && isApiError(err) && err.httpStatus !== 401) bannerStore.showFromApiError(err)
  } finally {
    if (sequence === loadSequence) loading.value = false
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

function handleModalError(error: unknown): void {
  console.error('打开审计明细失败', error)
  Message.error('弹窗打开失败，请重试')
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
        <h2 class="tomori-page-title">操作审计日志</h2>
        <p class="admin-page-description">按操作人、业务动作与请求状态追溯操作记录，查看请求载荷和业务快照。</p>
      </div>
      <a-button :loading="loading" :disabled="loading" @click="load()">刷新</a-button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="audit-filter-title">
      <div class="admin-section-heading">
        <h3 id="audit-filter-title">检索操作记录</h3>
        <p class="admin-section-hint">可组合操作人、动作、资源及请求结果筛选。</p>
      </div>
      <div class="filter-row">
        <label class="filter-field">
          <span class="filter-label">操作人</span>
          <a-select :model-value="filters.actor_account_id" allow-clear allow-search placeholder="全部操作人" @change="(value) => { filters.actor_account_id = typeof value === 'number' ? value : undefined }">
            <a-option v-for="acc in metadataStore.accounts" :key="acc.id" :value="acc.id">{{ acc.full_name }}</a-option>
          </a-select>
        </label>
        <div class="filter-field filter-field--wide">
          <label class="filter-label" for="audit-action">业务动作</label>
          <a-input v-model="filters.action" :input-attrs="{ id: 'audit-action' }" placeholder="请输入业务动作" @press-enter="handleSearch" />
        </div>
        <div class="filter-field filter-field--compact">
          <label class="filter-label" for="audit-resource">资源类型</label>
          <a-input v-model="filters.resource_type" :input-attrs="{ id: 'audit-resource' }" placeholder="请输入资源类型" @press-enter="handleSearch" />
        </div>
        <div class="filter-field filter-field--compact">
          <label class="filter-label" for="audit-ticket">工单 ID</label>
          <a-input v-model="filters.ticket_id" :input-attrs="{ id: 'audit-ticket', type: 'number' }" placeholder="请输入工单 ID" @press-enter="handleSearch" />
        </div>
        <div class="filter-field filter-field--compact">
          <label class="filter-label" for="audit-status">HTTP 状态</label>
          <a-input v-model="filters.response_status" :input-attrs="{ id: 'audit-status', type: 'number' }" placeholder="请输入 HTTP 状态" @press-enter="handleSearch" />
        </div>
        <div class="filter-actions">
          <a-button type="primary" :disabled="loading" @click="handleSearch">筛选</a-button>
          <a-button @click="handleReset">重置</a-button>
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
        <a-table :data="logs" :loading="loading" :pagination="false" row-key="id" size="medium" :scroll="{ x: 1100 }">
          <template #tr="{ rowIndex }"><tr :data-testid="`audit-log-row-${rowIndex}`" /></template>
          <template #columns>
            <a-table-column title="时间"><template #cell="{ record }">{{ formatDateTime(record.created_at) }}</template></a-table-column>
            <a-table-column title="操作人"><template #cell="{ record }"><div class="cell-stack"><span>{{ record.actor_username || '匿名' }}</span><span class="cell-secondary">{{ record.actor_role_code ? ((ROLE_LABELS as Record<string, string>)[record.actor_role_code] ?? record.actor_role_code) : '-' }}</span></div></template></a-table-column>
            <a-table-column title="动作"><template #cell="{ record }">{{ AUDIT_ACTION_LABELS[record.action] ?? record.action }}</template></a-table-column>
            <a-table-column title="资源 / 工单"><template #cell="{ record }"><div class="cell-stack"><span>{{ AUDIT_RESOURCE_TYPE_LABELS[record.resource_type] ?? record.resource_type }} #{{ record.resource_id || '-' }}</span><router-link v-if="record.ticket_id" :to="`/tickets/${record.ticket_id}`" class="admin-ticket-link">[工单#{{ record.ticket_id }}]</router-link></div></template></a-table-column>
            <a-table-column title="HTTP / 错误码"><template #cell="{ record }"><div class="cell-stack"><span><a-tag size="small" :color="record.response_status < 400 ? 'green' : 'red'">{{ record.response_status }}</a-tag></span><code v-if="record.error_code" class="cell-secondary">{{ record.error_code }}</code></div></template></a-table-column>
            <a-table-column title="请求编号"><template #cell="{ record }"><code>{{ record.request_id }}</code></template></a-table-column>
            <a-table-column title="幂等键"><template #cell="{ record }"><code>{{ record.idempotency_key || '—' }}</code></template></a-table-column>
            <a-table-column title="明细"><template #cell="{ record }"><a-button size="small" @click="openDetail(record as AuditLogOut)">快照</a-button></template></a-table-column>
          </template>
          <template #empty><strong>暂无审计记录</strong><p>调整筛选条件后重试。</p></template>
        </a-table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <a-pagination v-model:current="filters.page" :page-size="pageSize" :total="total" show-total @change="(p: number) => load(p)" />
      </div>
    </section>

    <AccessibleModal v-model:visible="detailDialogVisible" title="审计记录明细" width="760px" :render-to-body="false" @error="handleModalError">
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
          <h3 id="audit-request-title" class="admin-snapshot-heading">请求载荷</h3>
          <pre class="json-pre" tabindex="0" role="region" aria-label="请求载荷 JSON，可滚动查看">{{ JSON.stringify(activeLog.request_payload, null, 2) || 'null' }}</pre>
        </section>
        <section aria-labelledby="audit-snapshot-title">
          <h3 id="audit-snapshot-title" class="admin-snapshot-heading">业务快照</h3>
          <pre class="json-pre" tabindex="0" role="region" aria-label="业务快照 JSON，可滚动查看">{{ JSON.stringify(activeLog.business_snapshot_json, null, 2) || 'null' }}</pre>
        </section>
      </div>
      <template #footer>
        <a-button @click="detailDialogVisible = false">关闭</a-button>
      </template>
    </AccessibleModal>
  </div>
</template>
