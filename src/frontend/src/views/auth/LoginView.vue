<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { isApiError } from '@/shared/api'
import { ERROR_CODE_TEXT } from '@/shared/enums'
import { useAuthStore } from '@/stores/auth'

interface LoginErrorState {
  code: string
  message: string
}

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()

const username = ref('')
const secret = ref('')
const submitting = ref(false)
const loginError = ref<LoginErrorState | null>(null)

const canSubmit = computed<boolean>(
  () => !submitting.value && username.value.trim().length > 0 && secret.value.length > 0,
)

function resolveRedirectTarget(): string {
  const raw = route.query.redirect
  if (typeof raw === 'string' && raw.startsWith('/') && !raw.startsWith('//')) {
    return raw
  }
  return authStore.defaultHomeRoute
}

async function handleSubmit(): Promise<void> {
  if (!canSubmit.value) return
  submitting.value = true
  loginError.value = null

  try {
    await authStore.login(username.value.trim(), secret.value)
    await router.replace(resolveRedirectTarget())
  } catch (err: unknown) {
    if (isApiError(err)) {
      const code = err.error.code
      loginError.value = {
        code,
        message: err.error.message || ERROR_CODE_TEXT[code] || '登录失败，请检查账号或密码',
      }
    } else {
      loginError.value = {
        code: 'INTERNAL_ERROR',
        message: err instanceof Error ? err.message : '网络异常，请稍后重试',
      }
    }
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <main class="login-page">
    <div class="login-layout">
      <section class="login-intro" aria-labelledby="product-title">
        <div class="product-name"><span class="light-mark" aria-hidden="true"></span> Tomori · 公共照明运维</div>
        <h1 id="product-title">从现场发现，<br />到维修闭环。</h1>
        <p class="intro-copy">连接巡查、调度与维修，让每一张故障工单都有清晰的下一步。</p>
        <div class="workflow-note">
          <div><strong>巡查报障</strong><span>记录点位与照片，逐项确认故障。</span></div>
          <div><strong>区域派工</strong><span>核对人员与时限，跟进现场处置。</span></div>
          <div><strong>维修验收</strong><span>完成安全检查，留存维修证据。</span></div>
        </div>
      </section>
      <a-card class="login-card" aria-labelledby="login-title">
        <div class="login-header">
          <h2 id="login-title" class="login-title">登录工作台</h2>
          <p class="login-subtitle">使用管理员分配的账号登录。系统将进入角色对应的工作台。</p>
        </div>
        <a-alert
          v-if="loginError"
          data-testid="auth-login-error"
          :data-code="loginError.code"
          :title="loginError.message"
          type="error"
          :closable="false"
          show-icon
          class="login-alert"
        >
          <div class="login-error-code">错误码：{{ loginError.code }}</div>
        </a-alert>
        <a-form :model="{ username, secret }" layout="vertical" @submit-success="handleSubmit">
          <a-form-item field="username" label="用户名">
            <a-input v-model="username" :input-attrs="{ autocomplete: 'username', 'data-testid': 'auth-username-input' }" placeholder="请输入账号名" :disabled="submitting" size="large" />
          </a-form-item>
          <a-form-item field="secret" label="密码">
            <a-input-password v-model="secret" :input-attrs="{ autocomplete: 'current-password', 'data-testid': 'auth-password-input' }" placeholder="请输入密码" :disabled="submitting" size="large" />
          </a-form-item>
          <a-button html-type="submit" type="primary" long size="large" data-testid="auth-login-submit" :disabled="!canSubmit" :loading="submitting">{{ submitting ? '登录中...' : '登录' }}</a-button>
        </a-form>
        <p class="login-help">忘记密码或缺少区域授权时，请联系系统管理员。</p>
      </a-card>
    </div>
  </main>
</template>

<style scoped>
.login-page { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 48px 24px; background: var(--tomori-surface-muted); }
.login-layout { width: 100%; max-width: 1080px; display: grid; grid-template-columns: minmax(0, 1fr) minmax(320px, 410px); gap: 80px; align-items: center; }
.login-intro { min-width: 0; }
.product-name { display: flex; align-items: center; gap: 10px; font-size: 14px; color: var(--tomori-text-secondary); font-weight: 500; }
.light-mark { width: 8px; height: 24px; border-radius: 2px; background: #165dff; border-top: 7px solid #ffb65d; }
.login-intro h1 { margin: 28px 0 16px; font-size: clamp(28px, 4vw, 42px); line-height: 1.45; letter-spacing: .02em; font-weight: 600; color: var(--tomori-text); }
.intro-copy { font-size: 15px; color: var(--tomori-text-secondary); line-height: 1.8; max-width: 30em; margin: 0; }
.workflow-note { margin-top: 40px; display: flex; flex-direction: column; gap: 16px; border-left: 2px solid #bedaff; padding-left: 20px; }
.workflow-note div { display: flex; flex-direction: column; gap: 3px; }
.workflow-note strong { font-size: 14px; font-weight: 500; color: var(--tomori-text); }
.workflow-note span { color: var(--tomori-text-muted); font-size: 13px; }
.login-card { width: 100%; margin: 0; border: 1px solid var(--tomori-border); border-radius: 12px; }
.login-card :deep(.arco-card-body) { padding: 32px; }
.login-header { margin-bottom: 24px; }
.login-title { margin: 0 0 8px; font-size: 24px; font-weight: 600; color: var(--tomori-text); }
.login-subtitle { margin: 0; font-size: 13px; color: var(--tomori-text-secondary); line-height: 1.7; }
.login-alert { margin-bottom: 20px; }
.login-error-code { font-size: 12px; color: var(--tomori-text-secondary); margin-top: 4px; }
.login-form { display: flex; flex-direction: column; gap: 18px; }
.login-field { display: flex; flex-direction: column; gap: 6px; }
.login-field input { min-height: 44px; }
.login-label { font-size: 14px; font-weight: 500; color: var(--tomori-text); }
.login-submit-btn { width: 100%; min-height: 44px; margin-top: 6px; font-weight: 500; }
.login-help { margin: 20px 0 0; font-size: 12px; color: var(--tomori-text-muted); line-height: 1.7; }
@media (max-width: 800px) { .login-page { padding: 32px 20px; } .login-layout { max-width: 440px; grid-template-columns: 1fr; gap: 28px; } .login-intro h1 { font-size: 28px; margin: 16px 0 8px; } .login-intro h1 br { display: none; } .intro-copy { font-size: 13px; } .workflow-note { display: none; } }
@media (max-width: 420px) { .login-page { padding: 24px 16px; } .login-card :deep(.arco-card-body) { padding: 24px; } }
</style>
