<script setup lang="ts">
import { computed } from 'vue'
import { PRIORITY_META } from '@/shared/enums'
import type { PriorityCode } from '@/shared/types'

const props = defineProps<{
  priority: PriorityCode | null | undefined
  testid?: string
}>()

const meta = computed(() => (props.priority ? PRIORITY_META[props.priority] : null))
const colors = { primary: 'arcoblue', warning: 'orange', danger: 'red', info: 'gray' } as const
</script>

<template>
  <a-tag v-if="meta" :data-testid="testid" :data-priority="meta.code" :color="colors[meta.tagType]" size="small">
    {{ meta.code }} {{ meta.label }}
  </a-tag>
  <a-tag v-else :data-testid="testid" data-priority="" color="gray" size="small">
    未分级
  </a-tag>
</template>
