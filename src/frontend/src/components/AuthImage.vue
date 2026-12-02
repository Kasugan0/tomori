<script setup lang="ts">
import { onUnmounted, ref, watch } from 'vue'
import { fetchAuthenticatedMediaBlobUrl, fetchAuthenticatedUrlBlobUrl } from '@/shared/api'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'

const props = withDefaults(
  defineProps<{
    evidenceId?: number
    variant?: 'raw' | 'annotated'
    src?: string | null
    alt?: string
    aspectRatio?: string
  }>(),
  {
    evidenceId: undefined,
    variant: 'raw',
    src: null,
    alt: '巡查证据图',
    aspectRatio: undefined,
  },
)

const auth = useAuthStore(pinia)
const objectUrl = ref<string | null>(null)
const loadFailed = ref(false)
const loading = ref(false)
let ownedUrl: string | null = null
let generation = 0

function revoke(): void {
  if (ownedUrl) URL.revokeObjectURL(ownedUrl)
  ownedUrl = null
  objectUrl.value = null
}

function handleImageError(): void {
  revoke()
  loadFailed.value = true
}

async function loadImage(): Promise<void> {
  const request = ++generation
  revoke()
  loadFailed.value = false
  loading.value = false

  if (!props.evidenceId && !props.src) return

  if (props.src && (props.src.startsWith('blob:') || props.src.startsWith('data:'))) {
    objectUrl.value = props.src
    return
  }

  loading.value = true
  try {
    const url = props.evidenceId !== undefined
      ? await fetchAuthenticatedMediaBlobUrl(props.evidenceId, props.variant)
      : await fetchAuthenticatedUrlBlobUrl(props.src!)
    if (request !== generation) {
      URL.revokeObjectURL(url)
      return
    }
    ownedUrl = url
    objectUrl.value = url
  } catch {
    if (request === generation) loadFailed.value = true
  } finally {
    if (request === generation) loading.value = false
  }
}

watch(
  () => [props.evidenceId, props.variant, props.src, auth.sessionGeneration, auth.token],
  () => {
    void loadImage()
  },
  { immediate: true, flush: 'sync' },
)

onUnmounted(() => {
  generation += 1
  revoke()
})
</script>

<template>
  <div
    class="auth-image-box"
    :style="aspectRatio ? { aspectRatio } : undefined"
  >
    <div v-if="loading" class="auth-image-placeholder">加载中...</div>
    <img
      v-else-if="objectUrl"
      :src="objectUrl"
      :alt="alt"
      class="auth-image-el"
      @error="handleImageError"
    />
    <div v-else class="auth-image-placeholder">
      {{ loadFailed ? '暂无图像或无权访问' : '无图像' }}
    </div>
    <slot />
  </div>
</template>

<style scoped>
.auth-image-box {
  position: relative;
  width: 100%;
  background: #111827;
  border-radius: 4px;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}

.auth-image-el {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.auth-image-placeholder {
  padding: 24px 12px;
  color: #9ca3af;
  font-size: 13px;
}
</style>
