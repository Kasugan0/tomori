<script setup lang="ts">
import '@/styles/admin.css'
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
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

async function load(targetPage = page.value): Promise<void> {
  page.value = targetPage
  loading.value = true
  try {
    const [accRes, roleList] = await Promise.all([
      listAccountsApi({
        role_code: filters.value.role_code,
        status: filters.value.status,
        keyword: filters.value.keyword.trim() || undefined,
        page: page.value,
        page_size: pageSize.value,
      }),
      listRolesApi(),
    ])
    accounts.value = accRes.items
    total.value = accRes.total
    roles.value = roleList
  } catch {
    // 全局错误横幅已处理
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  void load(1)
}

function handleResetFilters(): void {
  filters.value = { role_code: undefined, status: undefined, keyword: '' }
  void load(1)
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
    ElMessage.warning('姓名必填')
    return
  }
  if (form.value.max_active_dispatch < 1 || form.value.max_active_dispatch > 20) {
    ElMessage.warning('在途派单上限须在 1–20 之间')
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
      ElMessage.success('账号信息已更新')
    } else {
      const uname = form.value.username.trim()
      if (!USERNAME_PATTERN.test(uname)) {
        ElMessage.warning('用户名须 3–64 位小写字母/数字开头，可含 _ . -')
        return
      }
      if (form.value.secret.length < 8) {
        ElMessage.warning('初始密码不少于 8 位')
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
      ElMessage.success('账号已创建')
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
    ElMessage.warning('新密码至少 8 位')
    return
  }
  saving.value = true
  try {
    await resetAccountPasswordApi(resetTarget.value.id, resetSecret.value)
    ElMessage.success(`已重置 ${resetTarget.value.username} 密码（旧 Token 已吊销）`)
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
      <button type="button" class="tomori-btn tomori-btn--primary" @click="openCreate">新建账号</button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="account-filter-title">
      <div class="admin-section-heading">
        <h3 id="account-filter-title">查找账号</h3>
        <p class="admin-section-hint">按角色、账号状态与人员信息查询。</p>
      </div>
      <div class="filter-row">
        <div class="filter-field">
          <label id="account-role-filter-label" class="filter-label">系统角色</label>
          <el-select v-model="filters.role_code" clearable :teleported="false" placeholder="全部角色" aria-label="系统角色">
            <el-option v-for="r in roleOptions" :key="r.code" :label="`${r.name} (${r.code})`" :value="r.code" />
          </el-select>
        </div>
        <div class="filter-field filter-field--compact">
          <label id="account-status-filter-label" class="filter-label">账号状态</label>
          <el-select v-model="filters.status" clearable :teleported="false" placeholder="全部状态" aria-label="账号状态">
            <el-option label="ACTIVE" value="ACTIVE" />
            <el-option label="DISABLED" value="DISABLED" />
            <el-option label="LOCKED" value="LOCKED" />
          </el-select>
        </div>
        <div class="filter-field filter-field--wide">
          <label class="filter-label" for="account-keyword">人员关键词</label>
          <input
            id="account-keyword"
            v-model="filters.keyword"
            class="tomori-input"
            placeholder="用户名 / 姓名 / 工号"
            @keyup.enter="handleSearch"
          />
        </div>
        <div class="filter-actions">
          <button type="button" class="tomori-btn tomori-btn--primary" :disabled="loading" @click="handleSearch">查询</button>
          <button type="button" class="tomori-btn" @click="handleResetFilters">重置</button>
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
        <table class="data-table">
          <thead>
            <tr>
              <th scope="col">ID</th>
              <th scope="col">用户名</th>
              <th scope="col">姓名</th>
              <th scope="col">工号 / 手机</th>
              <th scope="col">角色</th>
              <th scope="col">技能标签</th>
              <th scope="col">在途上限</th>
              <th scope="col">状态</th>
              <th scope="col">最近登录</th>
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td colspan="10" class="admin-table-state" role="status">正在加载账号列表…</td>
            </tr>
            <tr v-else-if="accounts.length === 0">
              <td colspan="10" class="admin-table-state"><strong>暂无账号</strong><p>调整筛选条件，或通过“新建账号”添加人员。</p></td>
            </tr>
            <tr v-for="acc in accounts" v-else :key="acc.id" :data-testid="`account-row-${acc.id}`">
              <td class="numeric">{{ acc.id }}</td>
              <td><code>{{ acc.username }}</code></td>
              <td class="cell-primary">
                {{ acc.full_name }}
                <el-tag v-if="acc.id === authStore.account?.id" size="small" type="primary">
                  本人
                </el-tag>
              </td>
              <td>
                <div class="cell-stack">
                  <span>{{ acc.employee_no || '—' }}</span>
                  <span class="cell-secondary numeric">{{ acc.phone || '—' }}</span>
                </div>
              </td>
              <td>
                <el-tag size="small">{{ ROLE_LABELS[acc.role_code] }} ({{ acc.role_code }})</el-tag>
              </td>
              <td class="cell-description">{{ acc.skills.join(', ') || '—' }}</td>
              <td class="numeric">{{ acc.max_active_dispatch }}</td>
              <td>
                <el-tag size="small" :type="acc.status === 'ACTIVE' ? 'success' : 'danger'">
                  {{ acc.status }}
                </el-tag>
              </td>
              <td class="timestamp">{{ formatDateTime(acc.last_login_at) }}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="tomori-btn admin-row-action" @click="openEdit(acc)">编辑</button>
                  <button type="button" class="tomori-btn admin-row-action" @click="openResetPassword(acc)">重置密码</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <el-pagination
          v-model:current-page="page"
          :page-size="pageSize"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="(p: number) => load(p)"
        />
      </div>
    </section>

    <el-dialog
      v-model="dialogVisible"
      :title="editing ? `编辑账号：${editing.username}` : '新建账号'"
      width="640px"
      :teleported="false"
    >
      <p class="admin-dialog-intro">{{ editing ? '用户名和角色创建后不可修改；当前登录管理员不能修改自己的账号状态。' : '为账号指定一个系统角色，并录入人员信息与初始密码。' }}</p>
      <div class="dialog-grid">
        <label>
          <div class="field-label">用户名</div>
          <input
            v-model="form.username"
            class="tomori-input"
            :disabled="Boolean(editing)"
            placeholder="小写字母/数字开头，3–64位"
          />
        </label>
        <label v-if="!editing">
          <div class="field-label">初始密码</div>
          <input v-model="form.secret" type="password" class="tomori-input" placeholder="至少 8 位" />
        </label>
        <label>
          <div class="field-label">姓名</div>
          <input v-model="form.full_name" class="tomori-input" />
        </label>
        <div>
          <div id="account-form-role-label" class="field-label">角色</div>
          <el-select v-model="form.role_code" :disabled="Boolean(editing)" :teleported="false" style="width: 100%" aria-label="角色">
            <el-option v-for="r in roleOptions" :key="r.code" :label="`${r.name} (${r.code})`" :value="r.code" />
          </el-select>
        </div>
        <label>
          <div class="field-label">工号（可选）</div>
          <input v-model="form.employee_no" class="tomori-input" placeholder="如 EMP-001" />
        </label>
        <label>
          <div class="field-label">手机号</div>
          <input v-model="form.phone" class="tomori-input" />
        </label>
        <label>
          <div class="field-label">邮箱（可选）</div>
          <input v-model="form.email" type="email" class="tomori-input" />
        </label>
        <label>
          <div class="field-label">在途派单上限（1–20）</div>
          <input v-model.number="form.max_active_dispatch" type="number" min="1" max="20" class="tomori-input" />
        </label>
        <div v-if="editing">
          <div id="account-form-status-label" class="field-label">账号状态（禁止修改自身状态）</div>
          <el-select
            v-model="form.status"
            :disabled="isEditingSelf"
            :teleported="false"
            style="width: 100%"
            aria-label="账号状态（禁止修改自身状态）"
          >
            <el-option label="ACTIVE" value="ACTIVE" />
            <el-option label="DISABLED" value="DISABLED" />
            <el-option label="LOCKED" value="LOCKED" />
          </el-select>
          <p v-if="isEditingSelf" class="field-help field-help--warning">
            不能修改当前登录管理员自己的账号状态
          </p>
        </div>
        <div class="field-full">
          <div id="account-skills-label" class="field-label">维修技能（多选）</div>
          <el-select v-model="form.skills" multiple :teleported="false" style="width: 100%" aria-label="维修技能（多选）">
            <el-option
              v-for="(label, code) in FAULT_TYPE_LABELS"
              :key="code"
              :label="label"
              :value="code"
            />
          </el-select>
        </div>
      </div>
      <template #footer>
        <button type="button" class="tomori-btn" @click="dialogVisible = false">取消</button>
        <button type="button" class="tomori-btn tomori-btn--primary" :disabled="saving" @click="handleSave">保存</button>
      </template>
    </el-dialog>

    <el-dialog v-model="resetDialogVisible" title="重置账号密码" width="440px" :teleported="false">
      <p class="admin-dialog-intro">重置后，该账号原有的登录凭证将失效，需使用新密码重新登录。</p>
      <label>
        <div class="field-label">为 {{ resetTarget?.username }} 设置新密码</div>
        <input v-model="resetSecret" type="password" class="tomori-input" placeholder="至少 8 位" />
      </label>
      <template #footer>
        <button type="button" class="tomori-btn" @click="resetDialogVisible = false">取消</button>
        <button type="button" class="tomori-btn tomori-btn--primary" :disabled="saving" @click="handleResetPassword">
          确认重置
        </button>
      </template>
    </el-dialog>
  </div>
</template>
