<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import type { TicketOperationKind } from '@/api/ticketOperation'
import { isApiError } from '@/shared/api'
import { confirmAction } from '@/shared/confirm'
import { useAuthStore } from '@/stores/auth'
import { useTicketsStore } from '@/stores/tickets'

const props = defineProps<{ ticketId: number }>()
const tickets = useTicketsStore()
const auth = useAuthStore()
type Notice = (typeof tickets.operationNotices)[number]
const emit = defineEmits<{ resolved: [ticketId: number, status: Notice, kind: TicketOperationKind] }>()

const operationLabels: Record<TicketOperationKind, string> = {
  confirm: '确认工单',
  cancel: '撤销误报',
  regrade: '调整优先级',
  dispatch: '派工',
  reassign: '改派',
  acceptance: '验收',
  reviewResolve: '人工复核裁决',
}
const notices: Record<Notice, string> = {
  COMMITTED: '此前的操作已提交。',
  ABANDONED_SAFE: '此前的操作已安全弃用，原请求无法再提交。',
  FENCED_RESULT_UNKNOWN: '此前一次操作的历史提交结果未知，原请求已失效。请核对最新工单，再决定是否发起新操作。',
  OLD_EPOCH_RESULT_UNKNOWN: '此前一次操作属于旧的系统代次，历史提交结果未知。请核对最新工单，再决定是否发起新操作。',
}
const operation = computed(() => tickets.recoverableOperations[props.ticketId])
const notice = computed(() => tickets.operationNotices[props.ticketId])
const checking = computed(() => tickets.checkingOperationIds.includes(props.ticketId))
const confirming = ref(false)
const busy = computed(() => confirming.value || checking.value || tickets.ticketIntents[props.ticketId]?.phase === 'inFlight')
const feedback = ref<{ operationId: string; text: string }>()
let active = true
onBeforeUnmount(() => { active = false })

async function recover(abandon = false): Promise<void> {
  const pending = operation.value
  if (!pending || busy.value || (abandon && tickets.operationStorageError)) return

  const id = props.ticketId
  const session = auth.sessionGeneration
  const sameContext = () => active && props.ticketId === id && auth.sessionGeneration === session &&
    auth.meLoaded && String(auth.account?.id) === pending.owner
  if (!sameContext()) return
  feedback.value = undefined
  try {
    if (abandon) {
      confirming.value = true
      const accepted = await confirmAction({
        title: `弃用工单 #${pending.ticket} 的操作？`,
        content: '弃用会阻止同一账号在同一工单、同一操作代次中尚未完成的请求，包括其他标签页的请求。已提交的操作不会回滚。',
        cancelText: '保留操作',
        okText: '确认弃用',
        okButtonProps: { status: 'danger' },
      })
      if (!accepted || !sameContext() || operation.value !== pending || checking.value ||
        tickets.operationStorageError || tickets.ticketIntents[id]?.phase === 'inFlight') return
    }

    const result = await tickets.recoverTicketOperation(id, abandon)
    if (!sameContext()) return
    if (result === 'UNKNOWN') {
      feedback.value = { operationId: pending.operationId, text: '提交结果仍未确定，请稍后再查询。' }
      return
    }
    emit('resolved', id, result, pending.kind)
  } catch (error) {
    if (!sameContext() || operation.value !== pending) return
    const text = isApiError(error) && error.error.code === 'OPERATION_BUSY'
      ? '此工单的操作正在处理，请稍后查询结果。'
      : '暂时无法确定操作结果，已保留待处理记录，请稍后查询。'
    feedback.value = { operationId: pending.operationId, text }
  } finally {
    if (abandon) confirming.value = false
  }
}
</script>

<template>
  <div v-if="operation || notice" class="recovery" :data-ticket-id="ticketId">
    <a-alert v-if="operation" data-testid="ticket-operation-pending" type="warning" show-icon>
      <strong>工单 #{{ operation.ticket }} 的「{{ operationLabels[operation.kind] }}」待确认结果</strong>
      <div class="recovery-actions">
        <a-button size="small" data-testid="ticket-operation-query" :disabled="busy" @click="recover()">
          查询结果
        </a-button>
        <a-button
          size="small"
          status="danger"
          data-testid="ticket-operation-abandon"
          :disabled="busy || tickets.operationStorageError"
          @click="recover(true)"
        >
          弃用操作
        </a-button>
      </div>
      <div aria-live="polite">
        <span v-if="checking">正在核对操作结果…</span>
        <span v-else-if="feedback && feedback.operationId === operation.operationId">{{ feedback.text }}</span>
      </div>
    </a-alert>
    <a-alert
      v-if="notice"
      data-testid="ticket-operation-notice"
      :type="notice === 'COMMITTED' ? 'success' : notice === 'ABANDONED_SAFE' ? 'info' : 'warning'"
      show-icon
    >
      工单 #{{ ticketId }}。{{ notices[notice] }}
    </a-alert>
  </div>
</template>

<style scoped>
.recovery {
  display: grid;
  gap: 8px;
}

.recovery-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 8px 0;
}
</style>
