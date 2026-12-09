<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Message } from '@arco-design/web-vue'
import { changePasswordApi } from '@/api/auth'
import GlobalErrorBanner from '@/components/GlobalErrorBanner.vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { useIsDesktop } from '@/shared/breakpoints'
import { isApiError } from '@/shared/api'
import { ROLE_LABELS, SCOPE_TYPE_LABELS } from '@/shared/enums'
import type { RoleCode } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

interface NavItem {
  id: string
  path: string
  label: string
  group: 'work' | 'system'
  roles: RoleCode[]
  desktopTestId?: string
  mobileTestId?: string
}

const DESKTOP_NAV_ITEMS: NavItem[] = [
  { id: 'dashboard', path: '/dashboard', label: '汇总看板', group: 'work', roles: ['ADMIN'] },
  { id: 'inspection', path: '/inspection/new', label: '巡查报障', group: 'work', roles: ['INSPECTOR'], desktopTestId: 'nav-desktop-inspection' },
  { id: 'workorders', path: '/tickets', label: '故障工单', group: 'work', roles: ['ADMIN', 'INSPECTOR'], desktopTestId: 'nav-desktop-workorders' },
  { id: 'dispatch', path: '/dispatch', label: '派工调度', group: 'work', roles: ['ADMIN'], desktopTestId: 'nav-desktop-dispatch' },
  { id: 'repairs', path: '/repairs', label: '我的维修', group: 'work', roles: ['TECHNICIAN'], desktopTestId: 'nav-desktop-repairs' },
  { id: 'notifications', path: '/notifications', label: '站内通知', group: 'work', roles: ['ADMIN', 'INSPECTOR', 'TECHNICIAN'], desktopTestId: 'nav-desktop-notifications' },
  { id: 'rules', path: '/admin/rules', label: '业务规则', group: 'system', roles: ['ADMIN'], desktopTestId: 'nav-desktop-rules' },
  { id: 'regions', path: '/admin/regions', label: '运维区域', group: 'system', roles: ['ADMIN'], desktopTestId: 'nav-desktop-regions' },
  { id: 'points', path: '/admin/points', label: '照明点位', group: 'system', roles: ['ADMIN'], desktopTestId: 'nav-desktop-points' },
  { id: 'assets', path: '/admin/assets', label: '设施资产', group: 'system', roles: ['ADMIN'], desktopTestId: 'nav-desktop-assets' },
  { id: 'scopes', path: '/admin/scopes', label: '区域授权', group: 'system', roles: ['ADMIN'], desktopTestId: 'nav-desktop-scopes' },
  { id: 'accounts', path: '/admin/accounts', label: '账号权限', group: 'system', roles: ['ADMIN'], desktopTestId: 'nav-desktop-accounts' },
  { id: 'audit', path: '/audit', label: '操作审计', group: 'system', roles: ['ADMIN'], desktopTestId: 'nav-desktop-audit' },
]

const MOBILE_PRIMARY_ITEMS: NavItem[] = [
  { id: 'inspection', path: '/inspection/new', label: '巡查报障', group: 'work', roles: ['INSPECTOR'], mobileTestId: 'nav-mobile-inspection' },
  { id: 'workorders', path: '/tickets', label: '工单', group: 'work', roles: ['ADMIN', 'INSPECTOR'], mobileTestId: 'nav-mobile-workorders' },
  { id: 'repairs', path: '/repairs', label: '维修', group: 'work', roles: ['TECHNICIAN'], mobileTestId: 'nav-mobile-repairs' },
  { id: 'notifications', path: '/notifications', label: '通知', group: 'work', roles: ['ADMIN', 'INSPECTOR', 'TECHNICIAN'], mobileTestId: 'nav-mobile-notifications' },
]

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const bannerStore = useErrorBannerStore()
const { isDesktop } = useIsDesktop()

const mobileMoreOpen = ref(false)
const passwordDialogVisible = ref(false)
const oldSecret = ref('')
const newSecret = ref('')
const changingPassword = ref(false)

const visibleDesktopNav = computed(() => {
  const role = authStore.roleCode
  return role ? DESKTOP_NAV_ITEMS.filter((item) => item.roles.includes(role)) : []
})
const navGroups = computed(() => [
  { key: 'work', title: '工单与现场', items: visibleDesktopNav.value.filter((item) => item.group === 'work') },
  { key: 'system', title: '基础与策略', items: visibleDesktopNav.value.filter((item) => item.group === 'system') },
].filter((group) => group.items.length > 0))
const visibleMobilePrimaryNav = computed(() => {
  const role = authStore.roleCode
  return role ? MOBILE_PRIMARY_ITEMS.filter((item) => item.roles.includes(role)) : []
})
const regionSummary = computed(() => {
  if (!authStore.scopeAuthorizations.length) return authStore.roleCode === 'ADMIN' ? '全区域管理员' : '暂无区域授权'
  const active = authStore.scopeAuthorizations.filter((s) => s.is_active)
  return active.length ? active.map((s) => `${s.region_name || s.region_code || `区域#${s.region_id}`}(${SCOPE_TYPE_LABELS[s.scope_type]})`).join('、') : '暂无有效授权'
})

function isActive(path: string): boolean { return route.path === path || route.path.startsWith(`${path}/`) }
function go(path: string): void { mobileMoreOpen.value = false; bannerStore.clear(); void router.push(path) }
function handleModalError(error: unknown): void {
  console.error('打开弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}
async function handleLogout(): Promise<void> {
  mobileMoreOpen.value = false
  bannerStore.clear()
  try {
    await authStore.logout()
  } catch {
    if (authStore.isAuthenticated) return
    Message.warning('退出请求失败，已清除本地登录状态')
  }
  if (!authStore.isAuthenticated) await router.replace('/login')
}
async function handleChangePassword(): Promise<void> {
  if (!oldSecret.value || !newSecret.value) return
  changingPassword.value = true
  try {
    await changePasswordApi({ old_password: oldSecret.value, new_password: newSecret.value })
    passwordDialogVisible.value = false
    oldSecret.value = ''; newSecret.value = ''
    Message.success('密码已修改，请重新登录')
    authStore.clearSession()
    await router.replace('/login')
  } catch (error) {
    if (isApiError(error) && error.httpStatus === 401 && ['TOKEN_INVALID', 'TOKEN_EXPIRED', 'TOKEN_MISSING'].includes(error.error.code)) {
      authStore.clearSession()
      await router.replace('/login')
      Message.error(error.error.message || '登录已过期，请重新登录')
    } else {
      Message.error(isApiError(error) ? (error.error.message || '修改密码失败，请重试') : '修改密码失败，请重试')
    }
  } finally { changingPassword.value = false }
}
</script>

<template>
  <div class="shell-root" :class="{ 'is-mobile': !isDesktop }">
    <aside v-if="isDesktop" class="shell-sidebar">
      <div class="shell-brand">
        <span class="brand-mark" aria-hidden="true"></span>
        <div>
          <div class="shell-brand-title">公共照明工单</div>
          <div class="shell-brand-sub">城市路灯巡查与维修</div>
        </div>
      </div>

      <div class="shell-user-card">
        <div class="shell-user-row">
          <div class="shell-user-name">{{ authStore.account?.full_name || authStore.account?.username || '已登录用户' }}</div>
          <a-tag data-testid="shell-user-role" :data-role="authStore.roleCode || ''" size="small" color="arcoblue">
            {{ authStore.roleCode ? ROLE_LABELS[authStore.roleCode] : '' }}
          </a-tag>
        </div>
        <div data-testid="shell-user-regions" class="shell-user-regions">{{ regionSummary }}</div>
      </div>

      <nav class="shell-nav" aria-label="主导航">
        <div v-for="group in navGroups" :key="group.key" class="nav-group">
          <div v-if="navGroups.length > 1" class="nav-group-title">{{ group.title }}</div>
          <button
            v-for="item in group.items"
            :key="item.id"
            type="button"
            class="shell-nav-item"
            :class="{ 'is-active': isActive(item.path) }"
            :aria-current="isActive(item.path) ? 'page' : undefined"
            :data-testid="item.desktopTestId"
            @click="go(item.path)"
          >
            {{ item.label }}
          </button>
        </div>
      </nav>

      <div class="shell-sidebar-footer">
        <a-button class="footer-btn" @click="passwordDialogVisible = true">修改密码</a-button>
        <a-button class="footer-btn logout-btn" data-testid="auth-logout-btn" @click="handleLogout">退出登录</a-button>
      </div>
    </aside>

    <header v-else class="shell-mobile-header">
      <div class="mobile-brand">
        <span class="brand-mark" aria-hidden="true"></span>
        <div class="mobile-brand-text">
          <div class="shell-mobile-title">公共照明工单</div>
          <div data-testid="shell-user-regions" class="shell-mobile-sub">{{ regionSummary }}</div>
        </div>
      </div>
      <div class="mobile-actions">
        <a-tag data-testid="shell-user-role" :data-role="authStore.roleCode || ''" size="small" color="arcoblue">
          {{ authStore.roleCode ? ROLE_LABELS[authStore.roleCode] : '' }}
        </a-tag>
        <a-button class="mobile-logout" data-testid="auth-logout-btn" @click="handleLogout">退出</a-button>
      </div>
    </header>

    <main class="shell-main">
      <div class="shell-content">
        <GlobalErrorBanner />
        <router-view />
      </div>
    </main>

    <nav v-if="!isDesktop" class="shell-mobile-tabbar" aria-label="底部导航">
      <button
        v-for="item in visibleMobilePrimaryNav"
        :key="item.id"
        type="button"
        class="shell-tab-item"
        :class="{ 'is-active': isActive(item.path) }"
        :aria-current="isActive(item.path) ? 'page' : undefined"
        :data-testid="item.mobileTestId"
        @click="go(item.path)"
      >
        {{ item.label }}
      </button>
      <button
        type="button"
        class="shell-tab-item"
        :class="{ 'is-active': mobileMoreOpen }"
        :aria-expanded="mobileMoreOpen"
        aria-controls="mobile-more-menu"
        data-testid="nav-mobile-more"
        @click="mobileMoreOpen = !mobileMoreOpen"
      >
        更多
      </button>
    </nav>

    <AccessibleModal v-if="!isDesktop" v-model:visible="mobileMoreOpen" title="工作台菜单" width="min(560px, 94vw)" :render-to-body="false" :closable="false" :footer="false" @error="handleModalError">
      <template #title>
        <div class="drawer-head">
          <strong>工作台菜单（{{ authStore.account?.full_name || authStore.account?.username || '已登录用户' }}）</strong>
          <a-button class="drawer-close" @click="mobileMoreOpen = false">关闭</a-button>
        </div>
      </template>
      <div id="mobile-more-menu" class="shell-mobile-drawer">
        <div v-if="authStore.scopeAuthorizations.some((x) => x.is_active)" class="drawer-scopes">
          <div v-for="s in authStore.scopeAuthorizations.filter((x) => x.is_active)" :key="s.id">
            {{ s.region_name || `区域#${s.region_id}` }}：{{ SCOPE_TYPE_LABELS[s.scope_type] }}
          </div>
        </div>
        <div class="drawer-links">
          <button v-for="item in visibleDesktopNav" :key="item.id" type="button" class="drawer-item" :class="{ 'is-active': isActive(item.path) }" @click="go(item.path)">
            {{ item.label }}
          </button>
          <button type="button" class="drawer-item" @click="mobileMoreOpen = false; passwordDialogVisible = true">修改密码</button>
        </div>
      </div>
    </AccessibleModal>

    <AccessibleModal v-model:visible="passwordDialogVisible" title="修改登录密码" width="min(380px, 92vw)" :render-to-body="false" :mask-closable="!changingPassword" :esc-to-close="!changingPassword" :closable="!changingPassword" @error="handleModalError">
      <div class="password-form">
        <label><span>原密码</span><a-input-password v-model="oldSecret" :disabled="changingPassword" placeholder="请输入原密码" /></label>
        <label><span>新密码（至少 8 位）</span><a-input-password v-model="newSecret" :disabled="changingPassword" placeholder="请输入新密码" /></label>
      </div>
      <template #footer>
        <a-button :disabled="changingPassword" @click="passwordDialogVisible = false">取消</a-button>
        <a-button type="primary" :loading="changingPassword" :disabled="changingPassword || !oldSecret || newSecret.length < 8" @click="handleChangePassword">确认修改</a-button>
      </template>
    </AccessibleModal>
  </div>
</template>

<style scoped>
.shell-root { display: flex; min-height: 100vh; background: var(--tomori-bg); }
.shell-root.is-mobile { flex-direction: column; padding-bottom: calc(68px + env(safe-area-inset-bottom, 0px)); }
.shell-sidebar {
  width: 240px;
  flex-shrink: 0;
  background: var(--tomori-surface);
  border-right: 1px solid var(--tomori-border);
  display: flex;
  flex-direction: column;
  padding: 16px 12px;
  position: sticky;
  top: 0;
  height: 100vh;
}
.shell-brand { display: flex; align-items: center; gap: 10px; padding: 4px 8px 16px; border-bottom: 1px solid var(--tomori-border); }
.brand-mark { width: 10px; height: 26px; border-radius: 3px; background: linear-gradient(180deg, #ffb65d 0%, #165dff 55%); flex-shrink: 0; }
.shell-brand-title { font-size: 16px; font-weight: 600; color: var(--tomori-text); line-height: 1.3; }
.shell-brand-sub { font-size: 12px; color: var(--tomori-text-muted); margin-top: 2px; }
.shell-user-card { margin: 12px 0; padding: 12px; background: var(--tomori-surface-muted); border-radius: 6px; }
.shell-user-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.shell-user-name { font-size: 14px; font-weight: 600; color: var(--tomori-text); }
.shell-user-regions { margin-top: 6px; font-size: 12px; color: var(--tomori-text-secondary); line-height: 1.5; word-break: break-word; }
.shell-nav { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; padding: 4px 0; }
.nav-group { display: flex; flex-direction: column; gap: 2px; }
.nav-group-title { padding: 4px 12px; font-size: 12px; color: var(--tomori-text-muted); font-weight: 500; }
.shell-nav-item {
  width: 100%;
  min-height: 38px;
  text-align: left;
  background: transparent;
  border: 0;
  border-radius: 4px;
  color: var(--tomori-text-secondary);
  padding: 8px 12px;
  font: inherit;
  cursor: pointer;
}
.shell-nav-item:hover { background: var(--tomori-surface-muted); color: var(--tomori-text); }
.shell-nav-item.is-active { background: #e8f3ff; color: #0e42d2; font-weight: 600; }
.shell-sidebar-footer { padding-top: 12px; border-top: 1px solid var(--tomori-border); display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.footer-btn { padding: 7px 10px; font-size: 13px; }
.logout-btn { color: var(--tomori-danger); border-color: #f98981; }
.logout-btn:hover:not(:disabled) { background: #ffece8; border-color: var(--tomori-danger); color: var(--tomori-danger); }
.shell-main { flex: 1; min-width: 0; padding: 24px; }
.shell-content { width: 100%; min-width: 0; }
.shell-root.is-mobile .shell-main { padding: 16px; }
.shell-mobile-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 12px;
  background: var(--tomori-surface);
  border-bottom: 1px solid var(--tomori-border);
}
.mobile-brand { display: flex; align-items: center; gap: 8px; min-width: 0; }
.mobile-brand-text { min-width: 0; }
.shell-mobile-title { font-size: 15px; font-weight: 600; color: var(--tomori-text); }
.shell-mobile-sub { font-size: 12px; color: var(--tomori-text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mobile-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
.mobile-logout { min-height: 32px; padding: 5px 10px; font-size: 12px; }
.shell-mobile-tabbar {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  min-height: 56px;
  padding-bottom: env(safe-area-inset-bottom, 0px);
  background: var(--tomori-surface);
  border-top: 1px solid var(--tomori-border);
  display: flex;
  z-index: 40;
}
.shell-tab-item { flex: 1; min-height: 48px; border: 0; background: transparent; font: inherit; font-size: 13px; color: var(--tomori-text-secondary); cursor: pointer; }
.shell-tab-item.is-active { color: #0e42d2; font-weight: 600; background: #f2f7ff; }
.shell-mobile-drawer { width: 100%; max-height: 65vh; overflow-y: auto; padding: 0 4px calc(8px + env(safe-area-inset-bottom, 0px)); }
.drawer-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 12px; }
.drawer-close { min-height: 32px; padding: 4px 10px; }
.drawer-scopes { font-size: 12px; color: var(--tomori-text-secondary); padding: 10px 12px; background: var(--tomori-surface-muted); border-radius: 6px; margin-bottom: 12px; }
.drawer-links { display: flex; flex-direction: column; gap: 4px; }
.drawer-item { width: 100%; min-height: 44px; text-align: left; border: 0; border-radius: 6px; background: var(--tomori-surface-muted); color: var(--tomori-text); padding: 10px 12px; font: inherit; cursor: pointer; }
.drawer-item.is-active { background: #e8f3ff; color: #0e42d2; font-weight: 600; }
.password-form { display: flex; flex-direction: column; gap: 12px; }
.password-form label { display: flex; flex-direction: column; gap: 4px; font-size: 13px; color: var(--tomori-text-secondary); }
</style>
