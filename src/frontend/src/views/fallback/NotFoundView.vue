<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()

function goHome(): void {
  void router.replace(authStore.isAuthenticated ? authStore.defaultHomeRoute : '/login')
}
</script>

<template>
  <main class="not-found-page" data-testid="not-found-page">
    <a-card class="fallback-box">
      <a-result status="404" subtitle="请检查访问路径，或返回工作台选择要处理的任务。">
        <template #title><h1 class="result-title">页面不存在</h1></template>
        <template #extra>
          <div class="fallback-path"><span>请求路径</span><code>{{ route.fullPath }}</code></div>
          <a-button type="primary" @click="goHome">{{ authStore.isAuthenticated ? '返回工作台首页' : '返回登录页' }}</a-button>
        </template>
      </a-result>
    </a-card>
  </main>
</template>

<style scoped>
.not-found-page { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 24px; background: var(--tomori-bg); }
.fallback-box { width: 100%; max-width: 620px; margin: 0; }
.fallback-box :deep(.arco-card-body) { padding: 32px; }
.product-name { color: var(--tomori-text-muted); font-size: 13px; margin-bottom: 32px; }
.result-title { margin: 0; font: inherit; }
.fallback-title { margin: 20px 0 12px; font-size: 24px; font-weight: 600; color: var(--tomori-text); }
.fallback-desc { margin: 0; font-size: 14px; color: var(--tomori-text-secondary); line-height: 1.8; }
.fallback-path { display: flex; flex-direction: column; gap: 6px; margin: 24px 0; padding: 16px; background: var(--tomori-surface-muted); border-radius: 6px; font-size: 13px; }
.fallback-path span { color: var(--tomori-text-muted); }
.fallback-path code { color: var(--tomori-text); overflow-wrap: anywhere; }
@media (max-width: 560px) { .not-found-page { padding: 16px; } .fallback-box :deep(.arco-card-body) { padding: 24px; } .fallback-title { font-size: 20px; } }
</style>
