<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { ReviewResolvePayload } from '@/api/operations'
import { useTicketActions, type TicketAction } from '@/features/tickets/actions'
import { REVIEW_RESOLUTION_LABELS } from '@/shared/enums'
import { formatFileSize } from '@/shared/format'
import type { FaultTicketDetailOut, ReviewResolution } from '@/shared/types'
import { validateStaticImageFiles } from '@/shared/upload'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useTicketsStore } from '@/stores/tickets'
import {
  allowsEvidenceSubmission,
  confirmDialog,
  isTicketWriteBlocked,
  readSubmissionTicket,
  uploadLimitError,
  uploadTicketEvidenceFiles,
  type EvidenceSubmission,
  type RetriedIntentSignal,
} from '../ticketDetailHelpers'

const props = defineProps<{
  ticket: FaultTicketDetailOut
  ticketId: number
  viewGeneration: number
  canReassignTicket: boolean
  canReviewResolve: boolean
  canCancelTicket: boolean
  lastRetriedIntent: RetriedIntentSignal | null
}>()

const emit = defineEmits<{
  'open-reassign': []
  success: [message: string]
  'clear-success': []
}>()

const authStore = useAuthStore()
const ticketsStore = useTicketsStore()
const bannerStore = useErrorBannerStore()
const uploadLimits = useUploadLimitsStore(pinia)
const allowsTicketAction = useTicketActions(authStore)

let mounted = true
onBeforeUnmount(() => {
  mounted = false
})

function isSameContext(generation: number, expectedTicketId: number): boolean {
  return mounted && generation === props.viewGeneration && props.ticketId === expectedTicketId
}

function canStartTicketAction(action: TicketAction, now?: number): boolean {
  return !isTicketWriteBlocked(ticketsStore, props.ticketId) && allowsTicketAction(action, props.ticket, now)
}

const ticketIntent = computed(() => ticketsStore.ticketIntents[props.ticketId])

// 撤销误报
const cancelSubmit = {
  isSubmitting: computed(() => ticketIntent.value?.kind === 'cancel' && ticketIntent.value.phase === 'inFlight'),
}
const cancelReason = ref('')
const cancelReasonInputRef = ref<{ focus: () => void } | null>(null)

// 人工复核裁决
const resolvePreparing = ref(false)
const resolveSubmit = {
  isSubmitting: computed(() => resolvePreparing.value || (ticketIntent.value?.kind === 'reviewResolve' && ticketIntent.value.phase === 'inFlight')),
}
const resolveResolution = ref<ReviewResolution | null>(null)
const resolveReason = ref('')
const resolveReasonInputRef = ref<{ focus: () => void } | null>(null)

// SPECIAL_CLOSE 督促留证字段
const resolveUrgedAt = ref('')
const resolveUrgedUnit = ref('')
const pendingUrgeFiles = ref<File[]>([])
const uploadedUrgeEvidenceIds = computed(() => ticketsStore.getUploadedEvidence(props.ticketId, 'urge'))
const urgeEvidenceError = ref<string | null>(null)
const urgeEvidenceUploading = ref(false)
const urgeFileInputRef = ref<HTMLInputElement | null>(null)
let urgeFileSelectionSeq = 0

const resolutionOptions: ReadonlyArray<{ value: ReviewResolution; label: string }> = [
  { value: 'APPROVE_REASSIGN', label: REVIEW_RESOLUTION_LABELS.APPROVE_REASSIGN },
  { value: 'SPECIAL_CLOSE', label: REVIEW_RESOLUTION_LABELS.SPECIAL_CLOSE },
  { value: 'TERMINATE_CANCEL', label: REVIEW_RESOLUTION_LABELS.TERMINATE_CANCEL },
]

const isSpecialClose = computed(() => resolveResolution.value === 'SPECIAL_CLOSE')

const canSubmitResolve = computed(() => {
  if (!props.canReviewResolve) return false
  if (resolveSubmit.isSubmitting.value || urgeEvidenceUploading.value || (pendingUrgeFiles.value.length > 0 && !uploadLimits.canUpload)) return false
  if (resolveResolution.value === null) return false
  const trimmed = resolveReason.value.trim()
  if (trimmed.length === 0) return false
  if (isSpecialClose.value) {
    if (trimmed.length < 10) return false
    const urgedAtMs = new Date(resolveUrgedAt.value).getTime()
    if (!resolveUrgedAt.value || Number.isNaN(urgedAtMs)) return false
    if (resolveUrgedUnit.value.trim().length === 0) return false
    if (uploadedUrgeEvidenceIds.value.length + pendingUrgeFiles.value.length === 0) return false
  }
  return true
})

function clearUrgeFields(): void {
  urgeFileSelectionSeq++
  resolveUrgedAt.value = ''
  resolveUrgedUnit.value = ''
  pendingUrgeFiles.value = []
  urgeEvidenceError.value = null
  if (urgeFileInputRef.value) {
    urgeFileInputRef.value.value = ''
  }
}

// 互斥纪律：非 SPECIAL_CLOSE 时三字段必须缺省，切换即清空防残留提交
watch(resolveResolution, (val) => {
  if (val !== 'SPECIAL_CLOSE') {
    clearUrgeFields()
  }
})

function resetTransientState(): void {
  clearUrgeFields()
  cancelReason.value = ''
  resolveResolution.value = null
  resolveReason.value = ''
  urgeEvidenceUploading.value = false
  resolvePreparing.value = false
}

watch(() => authStore.sessionGeneration, resetTransientState, { flush: 'sync' })
watch(() => props.ticketId, resetTransientState, { flush: 'sync' })

watch(() => props.lastRetriedIntent, (signal) => {
  if (!signal) return
  if (signal.kind === 'cancel') cancelReason.value = ''
  if (signal.kind === 'reviewResolve') {
    resolveResolution.value = null
    resolveReason.value = ''
    clearUrgeFields()
  }
}, { flush: 'sync' })

async function onUrgeFilesChange(event: Event): Promise<void> {
  if (!props.canReviewResolve || resolvePreparing.value) return
  const input = event.target as HTMLInputElement | null
  const files = input?.files ? Array.from(input.files) : []
  urgeEvidenceError.value = null
  if (files.length === 0) return

  const expectedTicketId = props.ticketId
  const generation = props.viewGeneration
  const session = authStore.sessionGeneration
  const selectionSeq = ++urgeFileSelectionSeq
  const combined = [...pendingUrgeFiles.value, ...files]
  const limitError = uploadLimitError(uploadLimits, combined)
  if (limitError) { urgeEvidenceError.value = limitError; if (input) input.value = ''; return }
  const validation = await validateStaticImageFiles(combined)
  if (!isSameContext(generation, expectedTicketId) || session !== authStore.sessionGeneration || selectionSeq !== urgeFileSelectionSeq || !props.canReviewResolve) return
  if (!validation.valid) {
    urgeEvidenceError.value = validation.message || '图片校验未通过'
    if (input) input.value = ''
    return
  }

  pendingUrgeFiles.value = [...pendingUrgeFiles.value, ...files]
  if (input) input.value = ''
}

function removePendingUrgeFile(idx: number): void {
  urgeFileSelectionSeq++
  pendingUrgeFiles.value = pendingUrgeFiles.value.filter((_, i) => i !== idx)
  urgeEvidenceError.value = null
}

function captureEvidenceSubmission(source: FaultTicketDetailOut): EvidenceSubmission {
  const id = source.id
  const generation = props.viewGeneration
  const session = authStore.sessionGeneration
  return {
    id,
    sessionCurrent: () => session === authStore.sessionGeneration,
    viewCurrent: () => session === authStore.sessionGeneration && isSameContext(generation, id),
  }
}

function focusResolveSection(): void {
  if (!props.canReviewResolve) return
  void nextTick(() => {
    resolveReasonInputRef.value?.focus()
  })
}

async function handleReviewResolve(): Promise<void> {
  const t = props.ticket
  if (!canSubmitResolve.value || resolveResolution.value === null) return
  const submission = captureEvidenceSubmission(t)
  const files = [...pendingUrgeFiles.value]
  const chosen = resolveResolution.value
  const uploadsEvidence = chosen === 'SPECIAL_CLOSE' && files.length > 0
  const reasonText = resolveReason.value.trim()
  const urgedAtValue = resolveUrgedAt.value
  const urgedUnitValue = resolveUrgedUnit.value.trim()
  const existingUrgeIds = [...uploadedUrgeEvidenceIds.value]

  resolvePreparing.value = true
  try {
    const ok = await confirmDialog(
      `确认执行人工复核裁决「${REVIEW_RESOLUTION_LABELS[chosen]}」？`,
      '确认复核裁决',
      '确认裁决',
      uploadsEvidence,
    )
    if (!ok || !submission.sessionCurrent() || (!uploadsEvidence && !submission.viewCurrent())) return

    if (submission.viewCurrent()) {
      bannerStore.clear()
      emit('clear-success')
    }
    let urgeIds = existingUrgeIds
    if (uploadsEvidence) {
      const uploadedIds = await uploadTicketEvidenceFiles(
        submission,
        files,
        'urge',
        {
          error: urgeEvidenceError,
          uploading: urgeEvidenceUploading,
          pending: pendingUrgeFiles,
          input: urgeFileInputRef,
          getSelectionVersion: () => urgeFileSelectionSeq,
        },
        {
          ticketsStore,
          bannerStore,
          getCurrentTicket: () => (mounted ? props.ticket : null),
          allowsTicketAction,
        },
      )
      if (uploadedIds.length === 0) return
      urgeIds = [...existingUrgeIds, ...uploadedIds]
      if (ticketsStore.staleTicketIds.includes(submission.id)) {
        if (submission.viewCurrent()) emit('success', '证据上传成功，请重新加载后继续提交复核裁决')
        return
      }
    }
    const payload: ReviewResolvePayload = { resolution: chosen, reason: reasonText }
    if (chosen === 'SPECIAL_CLOSE') {
      // datetime-local 为本地时间，toISOString 输出带 Z 的 UTC，满足带时区契约
      payload.urged_at = new Date(urgedAtValue).toISOString()
      payload.urged_unit = urgedUnitValue
      payload.urge_evidence_ids = urgeIds
    }
    if (uploadsEvidence) {
      const original = await readSubmissionTicket(submission, ticketsStore, mounted ? props.ticket : null)
      if (!allowsEvidenceSubmission('review-resolve', submission, original, ticketsStore, allowsTicketAction)) return
    } else if (!canStartTicketAction('review-resolve', Date.now())) return
    await ticketsStore.reviewResolve(submission.id, payload)
    if (!submission.viewCurrent()) return
    resolveResolution.value = null
    resolveReason.value = ''
    clearUrgeFields()
    emit('success', '管理员人工复核裁决已完成')
  } catch {
    // 全局错误横幅及共享恢复提示处理
  } finally {
    if (submission.viewCurrent()) resolvePreparing.value = false
  }
}

function focusCancelReason(): void {
  if (!canStartTicketAction('cancel', Date.now())) return
  void nextTick(() => {
    cancelReasonInputRef.value?.focus()
  })
}

async function handleCancelConfirm(): Promise<void> {
  const t = props.ticket
  if (!canStartTicketAction('cancel', Date.now()) || cancelReason.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = props.viewGeneration
  const reason = cancelReason.value.trim()
  const ok = await confirmDialog(
    '撤销后该点位释放重复报障限制，可重新报障。确认撤销本工单？',
    '确认撤销误报',
    '确认撤销',
  )
  if (!ok || !isSameContext(generation, expectedTicketId) || !canStartTicketAction('cancel', Date.now())) return

  bannerStore.clear()
  emit('clear-success')
  try {
    await ticketsStore.cancel(expectedTicketId, reason)
    if (!isSameContext(generation, expectedTicketId)) return
    cancelReason.value = ''
    emit('success', '工单已撤销，点位防重限制已释放')
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}
</script>

<template>
  <aside class="detail-sidebar">
    <div class="workspace-heading">
      <h2>工单管理</h2>
      <p>根据当前状态进行改派、复核或撤销。</p>
    </div>
    <!-- 管理员异常升级与人工复核裁决 -->
    <a-card v-if="authStore.roleCode === 'ADMIN'">
      <h3 class="section-heading">管理员改派与人工复核</h3>

      <div class="escalation-toolbar">
        <a-button
          data-testid="escalation-reassign-btn"
          status="warning"
          :disabled="!canReassignTicket"
          @click="emit('open-reassign')"
        >
          改派 / 超时升级改派
        </a-button>
        <a-button
          data-testid="escalation-manual-review-btn"
          :disabled="!canReviewResolve"
          @click="focusResolveSection"
        >
          进入人工复核裁决
        </a-button>
      </div>

      <div class="review-resolve-panel">
        <div class="filter-label" style="margin-bottom: 8px">
          复核裁决选项
        </div>
        <a-radio-group :model-value="resolveResolution ?? ''" class="radio-group-vertical" direction="vertical" name="review-resolution" :disabled="!canReviewResolve || resolvePreparing" @change="(value) => { resolveResolution = value ? value as ReviewResolution : null }">
          <a-radio v-for="opt in resolutionOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-radio>
        </a-radio-group>

        <div class="form-field" style="margin-top: 10px">
          <label><span class="filter-label">复核裁决理由</span><a-textarea ref="resolveReasonInputRef" v-model="resolveReason" :textarea-attrs="{ 'data-testid': 'escalation-resolve-reason-input' }" :disabled="!canReviewResolve || resolvePreparing" placeholder="请输入复核裁决理由" /></label>
          <div
            v-if="resolveResolution === 'SPECIAL_CLOSE' && resolveReason.trim().length > 0 && resolveReason.trim().length < 10"
            class="tomori-field-error"
          >
            特批关闭结案理由不得少于 10 个字，当前 {{ resolveReason.trim().length }} 字
          </div>
        </div>

        <div v-if="isSpecialClose" class="urge-fields-block">
          <label class="form-field"><span class="filter-label">督促时间 · 本地时间</span><a-input v-model="resolveUrgedAt" :input-attrs="{ type: 'datetime-local', 'data-testid': 'escalation-urged-at-input' }" :disabled="!canReviewResolve || resolvePreparing" /></label>

          <label class="form-field"><span class="filter-label">受督促单位 · 不超过 128 字</span><a-input v-model="resolveUrgedUnit" :input-attrs="{ maxlength: 128, 'data-testid': 'escalation-urged-unit-input' }" :disabled="!canReviewResolve || resolvePreparing" placeholder="请输入受督促单位名称" /></label>

          <div class="form-field">
            <label for="urge-evidence-file-input" class="filter-label">督促凭证附件 · {{ uploadLimits.limits ? `最多 ${uploadLimits.limits.max_files} 张，单张不超过 ${formatFileSize(uploadLimits.limits.max_file_bytes)}` : '正在获取上传限制' }}</label>
            <input
              id="urge-evidence-file-input"
              ref="urgeFileInputRef"
              type="file"
              multiple
              accept="image/jpeg,image/png,image/webp"
              data-testid="escalation-urge-evidence-input"
              :disabled="!canReviewResolve || resolvePreparing || urgeEvidenceUploading || !uploadLimits.canUpload"
              @change="onUrgeFilesChange"
            />
            <ul v-if="pendingUrgeFiles.length > 0" class="pending-file-list">
              <li
                v-for="(file, idx) in pendingUrgeFiles"
                :key="`urge-${file.name}-${idx}`"
                class="pending-file-item"
              >
                <span>{{ file.name }} · {{ formatFileSize(file.size) }}</span>
                <a-button
                  style="padding: 2px 8px; font-size: 12px"
                  :disabled="resolvePreparing"
                  @click="removePendingUrgeFile(idx)"
                >
                  移除
                </a-button>
              </li>
            </ul>
            <div v-if="uploadedUrgeEvidenceIds.length > 0" class="hint-text" style="margin-top: 4px">
              本会话已上传督促凭证 {{ uploadedUrgeEvidenceIds.length }} 份 · 页面刷新后暂存不保留；已上传文件在下方证据对照区查看，重新上传会新增附件
            </div>
            <div v-if="urgeEvidenceError" class="tomori-field-error">{{ urgeEvidenceError }}</div>
            <div
              v-else-if="uploadedUrgeEvidenceIds.length + pendingUrgeFiles.length === 0"
              class="hint-text"
            >
              未上传督促凭证不可提交特批关闭；页面刷新后需重新选择文件上传，会新增附件
            </div>
          </div>
        </div>

        <div class="form-actions-row">
          <a-button
            data-testid="escalation-resolve-btn"
            type="primary"
            :disabled="!canSubmitResolve"
            @click="handleReviewResolve"
          >
            {{ resolveSubmit.isSubmitting.value ? '裁决中...' : '提交人工复核裁决' }}
          </a-button>
        </div>
      </div>
    </a-card>

    <!-- 派工前撤销误报 -->
    <a-card>
      <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
        <h3 class="section-heading" style="margin: 0">派工前撤销误报</h3>
        <a-button
          data-testid="workorder-cancel-btn"
          status="danger"
          :disabled="!canCancelTicket"
          @click="focusCancelReason"
        >
          撤销误报
        </a-button>
      </div>
      <div class="cell-sub" style="margin-top: 6px">
        仅「待确认候选」与「待派工」状态的工单允许撤销；巡查员可撤销本人报障，或撤销本区域已获有效巡查授权的 AI 草稿；返修待派工需由管理员人工复核裁决。
      </div>
      <label class="form-field" style="margin-top: 10px"><span class="filter-label">撤销误报原因</span><a-textarea ref="cancelReasonInputRef" v-model="cancelReason" :textarea-attrs="{ 'data-testid': 'workorder-cancel-reason-input' }" :disabled="!canCancelTicket" placeholder="请输入撤销误报原因" /></label>
      <div class="form-actions-row">
        <a-button
          data-testid="workorder-cancel-confirm-btn"
          status="danger"
          :disabled="!canCancelTicket || cancelReason.trim().length === 0 || cancelSubmit.isSubmitting.value"
          @click="handleCancelConfirm"
        >
          {{ cancelSubmit.isSubmitting.value ? '撤销中...' : '确认撤销' }}
        </a-button>
      </div>
    </a-card>
  </aside>
</template>
