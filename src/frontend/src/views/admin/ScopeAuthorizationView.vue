<script setup lang="ts">
import '@/styles/admin.css'
import { computed, onMounted, ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { confirmAction } from '@/shared/confirm'
import {
  createScopeAuthorizationApi,
  deactivateScopeAuthorizationApi,
  listScopeAuthorizationsApi,
} from '@/api/auth'
import { isApiError } from '@/shared/api'
import { ROLE_LABELS, SCOPE_TYPE_LABELS } from '@/shared/enums'
import { formatDateTime } from '@/shared/format'
import type { AccountOut, ScopeAuthorizationOut, ScopeType } from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'

const bannerStore = useErrorBannerStore()
const metadataStore = useMetadataStore()

const scopes = ref<ScopeAuthorizationOut[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const dialogVisible = ref(false)
const saving = ref(false)

const filters = ref<{
  account_id: number | undefined
  region_id: number | undefined
  scope_type: ScopeType | undefined
  is_active: 'all' | 'true' | 'false'
}>({
  account_id: undefined,
  region_id: undefined,
  scope_type: undefined,
  is_active: 'true',
})

const form = ref({
  account_id: undefined as number | undefined,
  region_id: undefined as number | undefined,
  scope_type: 'REPAIR' as ScopeType,
  valid_from: '',
  valid_to: '',
  remark: '',
})

const accountMap = computed(() => {
  const map = new Map<number, AccountOut>()
  for (const acc of metadataStore.accounts) {
    map.set(acc.id, acc)
  }
  return map
})

const regionMap = computed(() => {
  const map = new Map<number, string>()
  for (const r of metadataStore.regions) {
    map.set(r.id, `${r.name} (${r.region_code})`)
  }
  return map
})

let loadSequence = 0

async function load(targetPage = page.value): Promise<void> {
  page.value = targetPage
  const sequence = ++loadSequence
  loading.value = true
  try {
    const params = {
      account_id: filters.value.account_id,
      region_id: filters.value.region_id,
      scope_type: filters.value.scope_type,
      is_active: filters.value.is_active === 'true' ? true : filters.value.is_active === 'false' ? false : undefined,
      page: targetPage,
      page_size: pageSize.value,
    }
    while (true) {
      const res = await listScopeAuthorizationsApi(params, true)
      if (sequence !== loadSequence) return
      const lastPage = Math.max(1, Math.ceil(res.total / params.page_size))
      if (params.page > lastPage) {
        params.page = lastPage
        page.value = lastPage
        continue
      }
      scopes.value = res.items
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
    account_id: undefined,
    region_id: undefined,
    scope_type: undefined,
    is_active: 'all',
  }
  void load(1)
}

function handleModalError(error: unknown): void {
  console.error('打开授权弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

function openGrantDialog(): void {
  form.value = {
    account_id: undefined,
    region_id: metadataStore.regions[0]?.id,
    scope_type: 'REPAIR',
    valid_from: '',
    valid_to: '',
    remark: '',
  }
  dialogVisible.value = true
}

function handleAccountPick(accountId: number | undefined): void {
  if (accountId === undefined) return
  const acc = accountMap.value.get(accountId)
  if (!acc) return
  if (acc.role_code === 'INSPECTOR') form.value.scope_type = 'INSPECT'
  else if (acc.role_code === 'TECHNICIAN') form.value.scope_type = 'REPAIR'
  else if (acc.role_code === 'ADMIN') form.value.scope_type = 'MANAGE'
}

async function handleCreate(): Promise<void> {
  if (form.value.account_id === undefined || form.value.region_id === undefined) {
    Message.warning('请选择账号与区域')
    return
  }
  if (form.value.valid_from && form.value.valid_to) {
    if (new Date(form.value.valid_to).getTime() <= new Date(form.value.valid_from).getTime()) {
      Message.warning('过期时间必须晚于生效时间')
      return
    }
  }
  saving.value = true
  try {
    await createScopeAuthorizationApi({
      account_id: form.value.account_id,
      region_id: form.value.region_id,
      scope_type: form.value.scope_type,
      valid_from: form.value.valid_from ? new Date(form.value.valid_from).toISOString() : undefined,
      valid_to: form.value.valid_to ? new Date(form.value.valid_to).toISOString() : null,
      remark: form.value.remark.trim() || null,
    })
    Message.success('授权已授予')
    dialogVisible.value = false
    await load(1)
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    saving.value = false
  }
}

async function handleDeactivate(scope: ScopeAuthorizationOut): Promise<void> {
  const confirmed = await confirmAction({
    title: '停用授权确认',
    content: '软停用授权记录后保留历史派单外键引用，确认停用？',
    okText: '确认停用',
    cancelText: '取消',
    okButtonProps: { status: 'danger' },
  })
  if (!confirmed) return

  try {
    await deactivateScopeAuthorizationApi(scope.id)
    Message.success('已软停用该区域授权')
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  }
}

onMounted(async () => {
  bannerStore.clear()
  try {
    await Promise.all([metadataStore.loadAccounts(), metadataStore.loadRegions(), load(1)])
  } catch {
    // 全局错误横幅已处理
  }
})
</script>

<template>
  <div class="admin-page admin-page--scopes">
    <header class="admin-page-header">
      <div class="admin-heading">
        <h2 class="tomori-page-title">业务范围授权管理（区域 × 账号）</h2>
        <p class="admin-page-description">为账号授予指定区域的巡检、维修或管理权限，并维护授权生效时间与有效期限。</p>
      </div>
      <a-button type="primary" @click="openGrantDialog">新增区域授权</a-button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="scope-filter-title">
      <div class="admin-section-heading">
        <h3 id="scope-filter-title">筛选授权范围</h3>
        <p class="admin-section-hint">按账号、区域、授权类型与状态组合查询。</p>
      </div>
      <div class="filter-row">
        <label class="filter-field"><span class="filter-label">授权账号</span><a-select :model-value="filters.account_id" allow-clear allow-search placeholder="全部账号" @change="(value) => { filters.account_id = typeof value === 'number' ? value : undefined }"><a-option v-for="acc in metadataStore.accounts" :key="acc.id" :value="acc.id">{{ acc.full_name }} ({{ acc.username }})</a-option></a-select></label>
        <label class="filter-field"><span class="filter-label">区域范围</span><a-select :model-value="filters.region_id" allow-clear placeholder="全部区域" @change="(value) => { filters.region_id = typeof value === 'number' ? value : undefined }"><a-option v-for="r in metadataStore.regions" :key="r.id" :value="r.id">{{ r.name }}</a-option></a-select></label>
        <label class="filter-field"><span class="filter-label">授权类型</span><a-select :model-value="filters.scope_type" allow-clear placeholder="全部授权类型" @change="(value) => { filters.scope_type = value ? value as ScopeType : undefined }"><a-option v-for="(label, code) in SCOPE_TYPE_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
        <label class="filter-field filter-field--compact"><span class="filter-label">启用状态</span><a-select v-model="filters.is_active"><a-option value="all">全部状态</a-option><a-option value="true">仅已启用</a-option><a-option value="false">仅已停用</a-option></a-select></label>
        <div class="filter-actions">
          <a-button type="primary" :disabled="loading" @click="handleSearch">查询</a-button>
          <a-button @click="handleReset">重置</a-button>
        </div>
      </div>
      <p class="admin-context-note">软停用会使授权失效，授权记录与历史派单引用仍然保留。</p>
    </section>

    <section class="admin-panel admin-results" aria-labelledby="scope-results-title" :aria-busy="loading">
      <div class="admin-result-header">
        <div class="admin-result-heading">
          <h3 id="scope-results-title">授权记录</h3>
          <p>同时核对启用状态与有效期限。</p>
        </div>
        <span v-if="!loading" class="admin-result-total">共 <strong>{{ total }}</strong> 条授权</span>
      </div>
      <div class="admin-table-scroll" role="region" aria-label="区域业务授权列表，可横向滚动查看全部字段与操作" tabindex="0">
        <a-table :data="scopes" :loading="loading" :pagination="false" row-key="id" size="medium" :scroll="{ x: 1100 }">
          <template #tr="{ record }"><tr :data-testid="record ? `scope-row-${record.account_id}-${record.region_id}-${record.scope_type}` : undefined" /></template>
          <template #columns>
            <a-table-column title="授权ID" data-index="id" />
            <a-table-column title="账号"><template #cell="{ record }"><div v-if="accountMap.get(record.account_id)" class="cell-stack"><span>{{ accountMap.get(record.account_id)?.full_name }}</span><code class="cell-secondary">{{ accountMap.get(record.account_id)?.username }}</code></div><template v-else>#{{ record.account_id }}</template></template></a-table-column>
            <a-table-column title="运维区域"><template #cell="{ record }">{{ record.region_name || regionMap.get(record.region_id) || `区域#${record.region_id}` }}</template></a-table-column>
            <a-table-column title="权限类型"><template #cell="{ record }"><code>{{ record.scope_type }}</code></template></a-table-column>
            <a-table-column title="有效期"><template #cell="{ record }"><div class="cell-stack"><span>{{ formatDateTime(record.valid_from) }} 起</span><span class="cell-secondary">{{ record.valid_to ? `${formatDateTime(record.valid_to)} 止` : '无截止时间' }}</span></div></template></a-table-column>
            <a-table-column title="启用状态"><template #cell="{ record }"><a-tag size="small" :color="record.is_active ? 'green' : 'gray'">{{ record.is_active ? '已启用' : '已停用' }}</a-tag></template></a-table-column>
            <a-table-column title="备注"><template #cell="{ record }">{{ record.remark || '—' }}</template></a-table-column>
            <a-table-column title="操作"><template #cell="{ record }"><a-button v-if="record.is_active" status="danger" size="small" @click="handleDeactivate(record as ScopeAuthorizationOut)">软停用 (DELETE)</a-button></template></a-table-column>
          </template>
          <template #empty><strong>暂无授权记录</strong><p>调整账号或启用状态，或通过“新增区域授权”授予权限。</p></template>
        </a-table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <a-pagination v-model:current="page" :page-size="pageSize" :total="total" show-total @change="(p: number) => load(p)" />
      </div>
    </section>

    <AccessibleModal v-model:visible="dialogVisible" title="授予区域业务授权" width="560px" :render-to-body="false" :mask-closable="!saving" :esc-to-close="!saving" :closable="!saving" @error="handleModalError">
      <template #default="{ popupContainer }">
        <p class="admin-dialog-intro">选择账号与运维区域后确认授权类型。生效时间留空表示立即生效，过期时间留空表示长期有效。</p>
        <div class="dialog-grid dialog-grid--single">
          <label><div class="field-label">被授权账号</div><a-select v-model="form.account_id" allow-search :popup-container="popupContainer" :disabled="saving" @change="(value) => handleAccountPick(typeof value === 'number' ? value : undefined)"><a-option v-for="acc in metadataStore.accounts" :key="acc.id" :value="acc.id">{{ acc.full_name }} ({{ acc.username }} · {{ ROLE_LABELS[acc.role_code] }})</a-option></a-select></label>
          <label><div class="field-label">运维区域</div><a-select v-model="form.region_id" :popup-container="popupContainer" :disabled="saving"><a-option v-for="r in metadataStore.regions" :key="r.id" :value="r.id">{{ r.name }} ({{ r.region_code }})</a-option></a-select></label>
          <label><div class="field-label">授权类型 (scope_type)</div><a-select v-model="form.scope_type" :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in SCOPE_TYPE_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
          <label><div class="field-label">生效时间（留空表示立即生效）</div><a-input v-model="form.valid_from" :input-attrs="{ type: 'datetime-local' }" :disabled="saving" /></label>
          <label><div class="field-label">过期时间（留空表示长期有效）</div><a-input v-model="form.valid_to" :input-attrs="{ type: 'datetime-local' }" :disabled="saving" /></label>
          <label><div class="field-label">备注</div><a-input v-model="form.remark" placeholder="可选" :disabled="saving" /></label>
        </div>
      </template>
      <template #footer><a-button :disabled="saving" @click="dialogVisible = false">取消</a-button><a-button type="primary" :loading="saving" :disabled="saving" @click="handleCreate">确认授予</a-button></template>
    </AccessibleModal>
  </div>
</template>
