<script setup lang="ts">
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ROLE_LABELS } from '@/shared/enums'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()

const roleDisplay = computed<string>(() =>
  authStore.roleCode ? `${ROLE_LABELS[authStore.roleCode]} (${authStore.roleCode})` : '未登录',
)

const fromPath = computed<string>(() => {
  const raw = route.query.from
  if (typeof raw === 'string' && raw.length > 0) return raw
  if (Array.isArray(raw) && typeof raw[0] === 'string' && raw[0].length > 0) return raw[0]
  return ''
})

function goBackHome(): void {
  void router.replace(authStore.defaultHomeRoute)
}
</script>

<template>
  <section class="tomori-card fallback-box" data-testid="forbidden-page">
    <div class="status-code" aria-hidden="true">403</div>
    <h1 class="fallback-title">当前账号无权访问该页面</h1>
    <p class="fallback-desc">可以返回工作台继续处理已获授权的任务。如需访问此功能，请联系管理员核对角色和区域授权。</p>
    <dl class="fallback-context">
      <div><dt>当前登录角色</dt><dd>{{ roleDisplay }}</dd></div>
      <div v-if="fromPath"><dt>受限目标路径</dt><dd><code>{{ fromPath }}</code></dd></div>
    </dl>
    <button type="button" class="tomori-btn tomori-btn--primary" data-testid="forbidden-back-btn" @click="goBackHome">返回我的工作台</button>
  </section>
</template>

<style scoped>
.fallback-box { width: 100%; max-width: 660px; margin: 40px auto; padding: 32px; }
.status-code { color: var(--tomori-warning); background: #fff7e8; display: inline-block; padding: 4px 12px; border-radius: 4px; font-size: 14px; font-weight: 600; }
.fallback-title { margin: 20px 0 12px; font-size: 24px; font-weight: 600; color: var(--tomori-text); line-height: 1.4; }
.fallback-desc { margin: 0; color: var(--tomori-text-secondary); font-size: 14px; line-height: 1.8; }
.fallback-context { margin: 24px 0; padding: 16px; background: var(--tomori-surface-muted); border-radius: 6px; display: flex; flex-direction: column; gap: 12px; }
.fallback-context div { display: grid; grid-template-columns: 100px minmax(0, 1fr); gap: 12px; font-size: 13px; }
.fallback-context dt { color: var(--tomori-text-muted); }
.fallback-context dd { margin: 0; color: var(--tomori-text); overflow-wrap: anywhere; }
@media (max-width: 560px) { .fallback-box { margin: 16px auto; padding: 24px; } .fallback-title { font-size: 20px; } .fallback-context div { grid-template-columns: 1fr; gap: 4px; } }
</style>
