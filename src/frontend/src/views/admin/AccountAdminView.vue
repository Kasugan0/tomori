<script setup lang="ts">
import '@/styles/admin.css'
import { computed, onMounted, ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import {
  createAccountApi,
  listAccountsApi,
  listRolesApi,
  resetAccountPasswordApi,
  updateAccountApi,
} from '@/api/auth'
import { isApiError } from '@/shared/api'
import { FAULT_TYPE_LABELS, ROLE_LABELS } from '@/shared/enums'
import { formatDateTime } from '@/shared/format'
import type { AccountOut, AccountStatus, RoleCode, RoleOut } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

const USERNAME_PATTERN = /^[a-z0-9][a-z0-9_.-]{2,63}$/

const authStore = useAuthStore()
const bannerStore = useErrorBannerStore()

const accounts = ref<AccountOut[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const roles = ref<RoleOut[]>([])
const loading = ref(false)
const saving = ref(false)

const filters = ref<{
  role_code: RoleCode | undefined
  status: AccountStatus | undefined
  keyword: string
}>({
  role_code: undefined,
  status: undefined,
  keyword: '',
})

const dialogVisible = ref(false)
const editing = ref<AccountOut | null>(null)
const form = ref({
  username: '',
  secret: '',
  full_name: '',
  role_code: 'TECHNICIAN' as RoleCode,
  employee_no: '',
  phone: '',
  email: '',
  skills: [] as string[],
  max_active_dispatch: 3,
  status: 'ACTIVE' as AccountStatus,
})

const resetDialogVisible = ref(false)
const resetTarget = ref<AccountOut | null>(null)
const resetSecret = ref('')

const isEditingSelf = computed(() => Boolean(editing.value && editing.value.id === authStore.account?.id))

const roleOptions = computed<RoleOut[]>(() => {
  if (roles.value.length > 0) return roles.value
  return (Object.keys(ROLE_LABELS) as RoleCode[]).map((code, idx) => ({
    id: idx + 1,
    code,
    name: ROLE_LABELS[code],
    description: null,
  }))
})

let loadSequence = 0

async function load(targetPage = page.value): Promise<void> {
  page.value = targetPage
  const sequence = ++loadSequence
  loading.value = true
  try {
    const params = {
      role_code: filters.value.role_code,
      status: filters.value.status,
      keyword: filters.value.keyword.trim() || undefined,
      page: targetPage,
      page_size: pageSize.value,
    }
    const roleRequest = listRolesApi(true)
    while (true) {
      const [accRes, roleList] = await Promise.all([listAccountsApi(params, true), roleRequest])
      if (sequence !== loadSequence) return
      const lastPage = Math.max(1, Math.ceil(accRes.total / params.page_size))
      if (params.page > lastPage) {
        params.page = lastPage
        page.value = lastPage
        continue
      }
      accounts.value = accRes.items
      total.value = accRes.total
      roles.value = roleList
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

function handleResetFilters(): void {
  filters.value = { role_code: undefined, status: undefined, keyword: '' }
  void load(1)
}

function handleModalError(error: unknown): void {
  console.error('打开账号弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

function openCreate(): void {
  editing.value = null
  form.value = {
    username: '',
    secret: '',
    full_name: '',
    role_code: 'TECHNICIAN',
    employee_no: '',
    phone: '',
    email: '',
    skills: [],
    max_active_dispatch: 3,
    status: 'ACTIVE',
  }
  dialogVisible.value = true
}

function openEdit(acc: AccountOut): void {
  editing.value = acc
  form.value = {
    username: acc.username,
    secret: '',
    full_name: acc.full_name,
    role_code: acc.role_code,
    employee_no: acc.employee_no ?? '',
    phone: acc.phone ?? '',
    email: acc.email ?? '',
    skills: [...acc.skills],
    max_active_dispatch: acc.max_active_dispatch,
    status: acc.status,
  }
  dialogVisible.value = true
}

function openResetPassword(acc: AccountOut): void {
  resetTarget.value = acc
  resetSecret.value = ''
  resetDialogVisible.value = true
}

async function handleSave(): Promise<void> {
  if (!form.value.full_name.trim()) {
    Message.warning('姓名必填')
    return
  }
  if (!Number.isInteger(form.value.max_active_dispatch) || form.value.max_active_dispatch < 1 || form.value.max_active_dispatch > 20) {
    Message.warning('在途派单上限须在 1–20 之间')
    return
  }
  saving.value = true
  try {
    if (editing.value) {
      const isSelf = editing.value.id === authStore.account?.id
      await updateAccountApi(editing.value.id, {
        full_name: form.value.full_name.trim(),
        employee_no: form.value.employee_no.trim() || null,
        phone: form.value.phone.trim() || null,
        email: form.value.email.trim() || null,
        skills: form.value.skills,
        max_active_dispatch: form.value.max_active_dispatch,
        status: isSelf ? undefined : form.value.status,
      })
      Message.success('账号信息已更新')
    } else {
      const uname = form.value.username.trim()
      if (!USERNAME_PATTERN.test(uname)) {
        Message.warning('用户名须 3–64 位小写字母/数字开头，可含 _ . -')
        return
      }
      if (form.value.secret.length < 8) {
        Message.warning('初始密码不少于 8 位')
        return
      }
      await createAccountApi({
        username: uname,
        password: form.value.secret,
        full_name: form.value.full_name.trim(),
        role_code: form.value.role_code,
        employee_no: form.value.employee_no.trim() || null,
        phone: form.value.phone.trim() || null,
        email: form.value.email.trim() || null,
        skills: form.value.skills,
        max_active_dispatch: form.value.max_active_dispatch,
      })
      Message.success('账号已创建')
    }
    dialogVisible.value = false
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    saving.value = false
  }
}

async function handleResetPassword(): Promise<void> {
  if (!resetTarget.value || resetSecret.value.length < 8) {
    Message.warning('新密码至少 8 位')
    return
  }
  saving.value = true
  try {
    await resetAccountPasswordApi(resetTarget.value.id, resetSecret.value)
    Message.success(`已重置 ${resetTarget.value.username} 密码（旧 Token 已吊销）`)
    resetDialogVisible.value = false
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  bannerStore.clear()
  void load(1)
})
</script>

<template>
  <div class="admin-page admin-page--accounts">
    <header class="admin-page-header">
      <div class="admin-heading">
        <h2 class="tomori-page-title">账号与角色管理（一账号一角色）</h2>
        <p class="admin-page-description">管理人员资料、维修技能与在途派单上限，维护账号状态及登录凭证。</p>
      </div>
      <a-button type="primary" @click="openCreate">新建账号</a-button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="account-filter-title">
      <div class="admin-section-heading">
        <h3 id="account-filter-title">查找账号</h3>
        <p class="admin-section-hint">按角色、账号状态与人员信息查询。</p>
      </div>
      <div class="filter-row">
        <label class="filter-field">
          <span class="filter-label">系统角色</span>
          <a-select :model-value="filters.role_code" allow-clear placeholder="全部角色" @change="(value) => { filters.role_code = value ? value as RoleCode : undefined }">
            <a-option v-for="r in roleOptions" :key="r.code" :value="r.code">{{ r.name }} ({{ r.code }})</a-option>
          </a-select>
        </label>
        <label class="filter-field filter-field--compact">
          <span class="filter-label">账号状态</span>
          <a-select :model-value="filters.status" allow-clear placeholder="全部状态" @change="(value) => { filters.status = value ? value as AccountStatus : undefined }">
            <a-option value="ACTIVE">ACTIVE</a-option><a-option value="DISABLED">DISABLED</a-option><a-option value="LOCKED">LOCKED</a-option>
          </a-select>
        </label>
        <div class="filter-field filter-field--wide">
          <label class="filter-label" for="account-keyword">人员关键词</label>
          <a-input v-model="filters.keyword" :input-attrs="{ id: 'account-keyword' }" placeholder="用户名 / 姓名 / 工号" @press-enter="handleSearch" />
        </div>
        <div class="filter-actions">
          <a-button type="primary" :disabled="loading" @click="handleSearch">查询</a-button>
          <a-button @click="handleResetFilters">重置</a-button>
        </div>
      </div>
      <div v-if="roles.length > 0" class="admin-role-reference">
        <span class="filter-label">系统角色字典</span>
        <div class="admin-role-list">
          <div v-for="r in roles" :key="r.id" class="admin-role-item">
            <strong>{{ r.name }}</strong><code class="admin-role-code">{{ r.code }}</code>
            <p v-if="r.description">{{ r.description }}</p>
          </div>
        </div>
      </div>
    </section>

    <section class="admin-panel admin-results" aria-labelledby="account-results-title" :aria-busy="loading">
      <div class="admin-result-header">
        <div class="admin-result-heading">
          <h3 id="account-results-title">账号列表</h3>
          <p>每个账号对应一个系统角色，区域业务权限由业务范围授权管理。</p>
        </div>
        <span v-if="!loading" class="admin-result-total">共 <strong>{{ total }}</strong> 个账号</span>
      </div>
      <div class="admin-table-scroll" role="region" aria-label="账号列表，可横向滚动查看全部字段与操作" tabindex="0">
        <a-table :data="accounts" :loading="loading" :pagination="false" row-key="id" size="medium" :scroll="{ x: 1200 }">
          <template #tr="{ record }"><tr :data-testid="record ? `account-row-${record.id}` : undefined" /></template>
          <template #columns>
            <a-table-column title="ID" data-index="id" />
            <a-table-column title="用户名"><template #cell="{ record }"><code>{{ record.username }}</code></template></a-table-column>
            <a-table-column title="姓名"><template #cell="{ record }">{{ record.full_name }} <a-tag v-if="record.id === authStore.account?.id" size="small" color="arcoblue">本人</a-tag></template></a-table-column>
            <a-table-column title="工号 / 手机"><template #cell="{ record }"><div class="cell-stack"><span>{{ record.employee_no || '—' }}</span><span class="cell-secondary numeric">{{ record.phone || '—' }}</span></div></template></a-table-column>
            <a-table-column title="角色"><template #cell="{ record }"><a-tag size="small">{{ ROLE_LABELS[(record as AccountOut).role_code] }} ({{ record.role_code }})</a-tag></template></a-table-column>
            <a-table-column title="技能标签"><template #cell="{ record }">{{ record.skills.join(', ') || '—' }}</template></a-table-column>
            <a-table-column title="在途上限" data-index="max_active_dispatch" />
            <a-table-column title="状态"><template #cell="{ record }"><a-tag size="small" :color="record.status === 'ACTIVE' ? 'green' : 'red'">{{ record.status }}</a-tag></template></a-table-column>
            <a-table-column title="最近登录"><template #cell="{ record }">{{ formatDateTime(record.last_login_at) }}</template></a-table-column>
            <a-table-column title="操作"><template #cell="{ record }"><div class="row-actions"><a-button size="small" @click="openEdit(record as AccountOut)">编辑</a-button><a-button size="small" @click="openResetPassword(record as AccountOut)">重置密码</a-button></div></template></a-table-column>
          </template>
          <template #empty><strong>暂无账号</strong><p>调整筛选条件，或通过“新建账号”添加人员。</p></template>
        </a-table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <a-pagination v-model:current="page" :page-size="pageSize" :total="total" show-total @change="(p: number) => load(p)" />
      </div>
    </section>

    <AccessibleModal v-model:visible="dialogVisible" :title="editing ? `编辑账号：${editing.username}` : '新建账号'" width="640px" :render-to-body="false" :mask-closable="!saving" :esc-to-close="!saving" :closable="!saving" @error="handleModalError">
      <template #default="{ popupContainer }">
        <p class="admin-dialog-intro">{{ editing ? '用户名和角色创建后不可修改；当前登录管理员不能修改自己的账号状态。' : '为账号指定一个系统角色，并录入人员信息与初始密码。' }}</p>
        <div class="dialog-grid">
          <label><div class="field-label">用户名</div><a-input v-model="form.username" :disabled="Boolean(editing) || saving" placeholder="小写字母/数字开头，3–64位" /></label>
          <label v-if="!editing"><div class="field-label">初始密码</div><a-input-password v-model="form.secret" :disabled="saving" placeholder="至少 8 位" /></label>
          <label><div class="field-label">姓名</div><a-input v-model="form.full_name" :disabled="saving" /></label>
          <label><div class="field-label">角色</div><a-select v-model="form.role_code" :disabled="Boolean(editing) || saving" :popup-container="popupContainer"><a-option v-for="r in roleOptions" :key="r.code" :value="r.code">{{ r.name }} ({{ r.code }})</a-option></a-select></label>
          <label><div class="field-label">工号（可选）</div><a-input v-model="form.employee_no" :disabled="saving" placeholder="如 EMP-001" /></label>
          <label><div class="field-label">手机号</div><a-input v-model="form.phone" :disabled="saving" /></label>
          <label><div class="field-label">邮箱（可选）</div><a-input v-model="form.email" :input-attrs="{ type: 'email' }" :disabled="saving" /></label>
          <label><div class="field-label">在途派单上限（1–20）</div><a-input :model-value="Number.isNaN(form.max_active_dispatch) ? '' : String(form.max_active_dispatch)" :input-attrs="{ type: 'number', min: 1, max: 20 }" :disabled="saving" @input="(value: string) => { form.max_active_dispatch = value.trim() ? Number(value) : NaN }" /></label>
          <label v-if="editing"><div class="field-label">账号状态（禁止修改自身状态）</div><a-select v-model="form.status" :disabled="isEditingSelf || saving" :popup-container="popupContainer"><a-option value="ACTIVE">ACTIVE</a-option><a-option value="DISABLED">DISABLED</a-option><a-option value="LOCKED">LOCKED</a-option></a-select><p v-if="isEditingSelf" class="field-help field-help--warning">不能修改当前登录管理员自己的账号状态</p></label>
          <label class="field-full"><div class="field-label">维修技能（多选）</div><a-select v-model="form.skills" multiple :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in FAULT_TYPE_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
        </div>
      </template>
      <template #footer><a-button :disabled="saving" @click="dialogVisible = false">取消</a-button><a-button type="primary" :loading="saving" :disabled="saving" @click="handleSave">保存</a-button></template>
    </AccessibleModal>

    <AccessibleModal v-model:visible="resetDialogVisible" title="重置账号密码" width="440px" :render-to-body="false" :mask-closable="!saving" :esc-to-close="!saving" :closable="!saving" @error="handleModalError">
      <p class="admin-dialog-intro">重置后，该账号原有的登录凭证将失效，需使用新密码重新登录。</p>
      <label><div class="field-label">为 {{ resetTarget?.username }} 设置新密码</div><a-input-password v-model="resetSecret" :disabled="saving" placeholder="至少 8 位" /></label>
      <template #footer><a-button :disabled="saving" @click="resetDialogVisible = false">取消</a-button><a-button type="primary" :loading="saving" :disabled="saving" @click="handleResetPassword">确认重置</a-button></template>
    </AccessibleModal>
  </div>
</template>
