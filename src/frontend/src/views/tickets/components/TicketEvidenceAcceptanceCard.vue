<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import AuthImage from '@/components/AuthImage.vue'
import { useTicketActions, type TicketAction } from '@/features/tickets/actions'
import {
  EVIDENCE_TYPE_LABELS,
  FAULT_TYPE_LABELS,
  MANUAL_NOTE_REQUIRED_FAULT_TYPES,
} from '@/shared/enums'
import { formatConfidence, formatDateTime, formatFileSize } from '@/shared/format'
import type {
  AcceptanceDecision,
  FaultEvidenceOut,
  FaultTicketDetailOut,
  FaultTicketOut,
  FaultType,
  ReworkOrderOut,
} from '@/shared/types'
import { validateStaticImageFiles } from '@/shared/upload'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useInspectionStore } from '@/stores/inspection'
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
  ticketWriteBlocked: boolean
  canConfirmDraft: boolean
  canAcceptTicket: boolean
  detailStale: boolean
  recoveryChecking: boolean
  detailLoadedSeq: number
  lastRetriedIntent: RetriedIntentSignal | null
}>()

const emit = defineEmits<{
  success: [message: string]
  'clear-success': []
  'open-draft-unavailable': []
}>()

const router = useRouter()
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
const recoverableOperation = computed(() => ticketsStore.recoverableOperations[props.ticketId])

// AI 候选草稿编辑 / 确认
const confirmSubmit = {
  isSubmitting: computed(() => ticketIntent.value?.kind === 'confirm' && ticketIntent.value.phase === 'inFlight'),
}
const draftSaving = ref(false)
const draftTitle = ref('')
const draftFaultType = ref<FaultType>('LAMP_OUT')
const draftDescription = ref('')
const draftManualNote = ref('')

const draftRequiresManualNote = computed(() =>
  MANUAL_NOTE_REQUIRED_FAULT_TYPES.includes(draftFaultType.value),
)

const faultTypeOptions = computed(() =>
  (Object.keys(FAULT_TYPE_LABELS) as FaultType[]).map((code) => ({
    value: code,
    label: FAULT_TYPE_LABELS[code],
  })),
)

function syncDraftFromTicket(detail: FaultTicketOut): void {
  draftTitle.value = detail.title
  draftFaultType.value = detail.fault_type
  draftDescription.value = detail.description ?? ''
  draftManualNote.value = ''
}

// 验收 & 返修
const acceptPreparing = ref(false)
const acceptSubmit = {
  isSubmitting: computed(() => acceptPreparing.value || (ticketIntent.value?.kind === 'acceptance' && ticketIntent.value.phase === 'inFlight')),
}
const acceptDecision = ref<AcceptanceDecision | null>(null)
const acceptComment = ref('')
const lastReworkCreated = ref<ReworkOrderOut | null>(null)
const pendingAcceptFiles = ref<File[]>([])
const uploadedAcceptEvidenceIds = computed(() => ticketsStore.getUploadedEvidence(props.ticketId, 'acceptance'))
const acceptPhotoError = ref<string | null>(null)
const acceptPhotoUploading = ref(false)
const acceptFileInputRef = ref<HTMLInputElement | null>(null)
let acceptFileSelectionSeq = 0

const canSubmitAcceptance = computed(() => {
  if (!props.canAcceptTicket) return false
  if (acceptSubmit.isSubmitting.value || acceptPhotoUploading.value || (pendingAcceptFiles.value.length > 0 && !uploadLimits.canUpload)) return false
  if (acceptDecision.value === null) return false
  if (acceptDecision.value === 'REJECTED' && acceptComment.value.trim().length === 0) return false
  return true
})

const preRepairEvidences = computed<FaultEvidenceOut[]>(() =>
  (props.ticket.evidences ?? []).filter(
    (ev) => ev.evidence_type === 'INSPECTION_PHOTO' || ev.evidence_type === 'ANNOTATED_PHOTO',
  ),
)

const postRepairEvidences = computed<FaultEvidenceOut[]>(() =>
  (props.ticket.evidences ?? []).filter(
    (ev) => ev.evidence_type === 'REPAIR_PHOTO' || ev.evidence_type === 'ACCEPTANCE_PHOTO',
  ),
)

function resetTransientState(): void {
  acceptFileSelectionSeq++
  draftSaving.value = false
  acceptDecision.value = null
  acceptComment.value = ''
  lastReworkCreated.value = null
  pendingAcceptFiles.value = []
  acceptPhotoError.value = null
  acceptPhotoUploading.value = false
  acceptPreparing.value = false
}

watch(() => props.detailLoadedSeq, () => {
  syncDraftFromTicket(props.ticket)
}, { immediate: true })

watch([() => props.ticketId, () => props.recoveryChecking], ([id, checking], [previousId]) => {
  if (id !== previousId || checking || recoverableOperation.value || !ticketsStore.operationNotices[id]) return
  if (!props.detailStale) syncDraftFromTicket(props.ticket)
})

watch(() => authStore.sessionGeneration, resetTransientState, { flush: 'sync' })
watch(() => props.ticketId, resetTransientState, { flush: 'sync' })

watch(() => props.lastRetriedIntent, (signal) => {
  if (!signal) return
  if (signal.kind === 'acceptance' && signal.result && typeof signal.result === 'object' && 'rework_order' in signal.result) {
    lastReworkCreated.value = (signal.result as { rework_order?: ReworkOrderOut | null }).rework_order ?? null
    acceptDecision.value = null
    acceptComment.value = ''
    pendingAcceptFiles.value = []
  }
}, { flush: 'sync' })

async function handleSaveDraft(): Promise<void> {
  const t = props.ticket
  if (!canStartTicketAction('confirm', Date.now()) || draftSaving.value || draftTitle.value.trim().length === 0) return
  if (draftRequiresManualNote.value && draftManualNote.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = props.viewGeneration
  bannerStore.clear()
  emit('clear-success')
  draftSaving.value = true
  try {
    const detail = await ticketsStore.updateDraft(expectedTicketId, {
      title: draftTitle.value.trim(),
      fault_type: draftFaultType.value,
      description: draftDescription.value.trim() || null,
      manual_note: draftManualNote.value.trim() || null,
    })
    if (!isSameContext(generation, expectedTicketId)) return
    syncDraftFromTicket(detail)
    emit('success', '草稿修改已保存')
  } catch {
    // 全局错误横幅处理
  } finally {
    if (isSameContext(generation, expectedTicketId)) draftSaving.value = false
  }
}

async function handleConfirmDraft(): Promise<void> {
  const t = props.ticket
  if (!canStartTicketAction('confirm', Date.now())) return
  const evidences = t.evidences.filter((ev) => ev.ai_result_json !== null)
  if (t.evidences.some((ev) => ev.analysis_id !== null && !ev.ai_result_json) ||
      !evidences.some((ev) => (ev.ai_result_json?.candidates.length ?? 0) > 0)) {
    emit('open-draft-unavailable')
    return
  }
  const inspection = useInspectionStore()
  const generation = props.viewGeneration
  if (inspection.files.length || inspection.hasAnalyzed || inspection.description.trim()) {
    const ok = await confirmDialog('继续将替换巡查页面当前未提交的内容，是否继续？', '恢复草稿')
    if (!ok || !isSameContext(generation, t.id) || !canStartTicketAction('confirm', Date.now())) return
  }
  inspection.resumeDraft(t, evidences)
  await router.push('/inspection/new')
}

function selectAcceptDecision(decision: AcceptanceDecision): void {
  if (!canStartTicketAction('acceptance', Date.now()) || acceptPreparing.value) return
  acceptDecision.value = decision
}

async function onAcceptanceFilesChange(event: Event): Promise<void> {
  if (!canStartTicketAction('acceptance', Date.now()) || acceptPreparing.value) return
  const input = event.target as HTMLInputElement | null
  const files = input?.files ? Array.from(input.files) : []
  acceptPhotoError.value = null
  if (files.length === 0) return

  const expectedTicketId = props.ticketId
  const generation = props.viewGeneration
  const session = authStore.sessionGeneration
  const selectionSeq = ++acceptFileSelectionSeq
  const combined = [...pendingAcceptFiles.value, ...files]
  const limitError = uploadLimitError(uploadLimits, combined)
  if (limitError) { acceptPhotoError.value = limitError; if (input) input.value = ''; return }
  const validation = await validateStaticImageFiles(combined)
  if (!isSameContext(generation, expectedTicketId) || session !== authStore.sessionGeneration || selectionSeq !== acceptFileSelectionSeq || !canStartTicketAction('acceptance', Date.now())) return
  if (!validation.valid) {
    acceptPhotoError.value = validation.message || '图片校验未通过'
    if (input) input.value = ''
    return
  }

  pendingAcceptFiles.value = [...pendingAcceptFiles.value, ...files]
  if (input) input.value = ''
}

function removePendingAcceptFile(idx: number): void {
  acceptFileSelectionSeq++
  pendingAcceptFiles.value = pendingAcceptFiles.value.filter((_, i) => i !== idx)
  acceptPhotoError.value = null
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

async function uploadAcceptFiles(submission: EvidenceSubmission, files: File[]): Promise<number[]> {
  return uploadTicketEvidenceFiles(
    submission,
    files,
    'acceptance',
    {
      error: acceptPhotoError,
      uploading: acceptPhotoUploading,
      pending: pendingAcceptFiles,
      input: acceptFileInputRef,
      getSelectionVersion: () => acceptFileSelectionSeq,
    },
    {
      ticketsStore,
      bannerStore,
      getCurrentTicket: () => (mounted ? props.ticket : null),
      allowsTicketAction,
    },
  )
}

async function handleManualUploadAcceptPhotos(): Promise<void> {
  const t = props.ticket
  if (!canStartTicketAction('acceptance', Date.now()) || acceptPreparing.value || acceptPhotoUploading.value || pendingAcceptFiles.value.length === 0) return
  const submission = captureEvidenceSubmission(t)
  const files = [...pendingAcceptFiles.value]
  bannerStore.clear()
  try {
    const uploadedIds = await uploadAcceptFiles(submission, files)
    if (!submission.viewCurrent() || uploadedIds.length === 0) return
    emit('success', '验收照片上传成功')
  } catch {
    // 校验提示或全局错误横幅处理
  }
}

async function handleSubmitAcceptance(): Promise<void> {
  const t = props.ticket
  if (!canSubmitAcceptance.value || !canStartTicketAction('acceptance', Date.now()) || acceptDecision.value === null) return
  const submission = captureEvidenceSubmission(t)
  const files = [...pendingAcceptFiles.value]
  const decision = acceptDecision.value
  const comment = acceptComment.value.trim() || null
  const existingAcceptIds = [...uploadedAcceptEvidenceIds.value]
  acceptPreparing.value = true

  try {
    if (decision === 'APPROVED') {
      const ok = await confirmDialog(
        '通过后工单将关闭，不可再次返修，是否确认验收通过？',
        '确认验收通过',
        '确认通过',
        files.length > 0,
      )
      if (!ok || !submission.sessionCurrent() || (files.length === 0 && !submission.viewCurrent())) return
    }

    if (submission.viewCurrent()) {
      bannerStore.clear()
      emit('clear-success')
      lastReworkCreated.value = null
    }
    let acceptIds = existingAcceptIds
    if (files.length > 0) {
      const uploadedIds = await uploadAcceptFiles(submission, files)
      if (uploadedIds.length === 0) return
      acceptIds = [...existingAcceptIds, ...uploadedIds]
      if (ticketsStore.staleTicketIds.includes(submission.id)) {
        if (submission.viewCurrent()) emit('success', '照片上传成功，请重新加载后继续提交验收')
        return
      }
    }
    if (files.length > 0) {
      const original = await readSubmissionTicket(submission, ticketsStore, mounted ? props.ticket : null)
      if (!allowsEvidenceSubmission('acceptance', submission, original, ticketsStore, allowsTicketAction)) return
    } else if (!canStartTicketAction('acceptance', Date.now())) return
    const res = await ticketsStore.submitAcceptance(submission.id, {
      decision,
      comment,
      evidence_ids: acceptIds.length > 0 ? acceptIds : undefined,
    })
    if (!submission.viewCurrent()) return
    if (res.decision === 'REJECTED' && res.rework_order) {
      lastReworkCreated.value = res.rework_order
    }
    acceptDecision.value = null
    acceptComment.value = ''
    emit('success', decision === 'APPROVED' ? '验收已通过，工单已关闭' : '已驳回返修')
  } catch {
    // 全局错误横幅及共享恢复提示处理
  } finally {
    if (submission.viewCurrent()) acceptPreparing.value = false
  }
}

defineExpose({
  handleSaveDraft,
})
</script>

<template>
  <div class="workspace-heading">
    <h2>证据与现场处置</h2>
    <p>核对报障与维修影像，完成当前工单的现场处置。</p>
  </div>
  <!-- AI 候选草稿人工确认 / 编辑 -->
  <a-card v-if="ticket.status === 'AI_CANDIDATE_PENDING' && canConfirmDraft">
    <h3 class="section-heading">AI 候选草稿人工确认与编辑</h3>

    <a-alert type="info" :closable="false" show-icon style="margin-bottom: 12px">
      AI 候选需由巡查员核对故障类型与现场情况后确认立单，确认后开始计算维修截止时间。
    </a-alert>

    <div v-if="ticket.evidences.length > 0" class="draft-evidences-grid">
      <div v-for="ev in ticket.evidences" :key="ev.id" class="draft-evidence-card">
        <AuthImage
          :evidence-id="ev.id"
          :variant="ev.annotated_url ? 'annotated' : 'raw'"
          :alt="`AI 候选证据 #${ev.id}`"
          aspect-ratio="4 / 3"
        />
        <div v-if="ev.ai_is_baseline_mode" class="baseline-note">
          当前为基线视觉模式，置信度不高于 0.65，请重点人工核对
        </div>
        <div v-if="ev.ai_result_json" class="draft-ai-summary">
          <div class="cell-sub">{{ ev.ai_result_json.disclaimer }}</div>
          <div
            v-for="cand in ev.ai_result_json.candidates"
            :key="cand.candidate_id"
            class="draft-cand-row"
          >
            <a-tag :color="cand.is_fault_candidate ? 'red' : 'gray'" size="small">{{ cand.is_fault_candidate ? (cand.candidate_fault_type ? FAULT_TYPE_LABELS[cand.candidate_fault_type] : '故障候选') : '正常参照' }}</a-tag>
            <span>置信度 {{ formatConfidence(cand.fused_confidence) }}</span>
            <span class="cell-sub">{{ cand.diagnostic_summary }}</span>
          </div>
        </div>
      </div>
    </div>

    <div class="form-grid" style="margin-top: 12px">
      <label class="form-field"><span class="filter-label">工单标题</span><a-input v-model="draftTitle" placeholder="请输入工单标题" /></label>

      <label class="form-field"><span class="filter-label">故障类型</span><a-select v-model="draftFaultType"><a-option v-for="opt in faultTypeOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option></a-select></label>
    </div>

    <label class="form-field" style="margin-top: 10px"><span class="filter-label">现场补充描述</span><a-textarea v-model="draftDescription" placeholder="可补充现场位置、灯杆状况等说明" /></label>

    <label v-if="draftRequiresManualNote" class="form-field" style="margin-top: 10px"><span class="filter-label" style="color: var(--tomori-danger)">人工判定依据</span><a-textarea v-model="draftManualNote" placeholder="请输入人工现场观察依据" /></label>

    <p class="cell-sub">请先保存本页草稿修改，再进入巡查页逐条处置；未保存的修改不会带入。</p>
    <div class="form-actions-row">
      <a-button
        :disabled="!canConfirmDraft || draftSaving || confirmSubmit.isSubmitting.value || draftTitle.trim().length === 0 || (draftRequiresManualNote && draftManualNote.trim().length === 0)"
        @click="handleSaveDraft"
      >
        {{ draftSaving ? '保存中...' : '保存草稿修改' }}
      </a-button>
      <a-button
        type="primary"
        :disabled="!canConfirmDraft"
        @click="handleConfirmDraft"
      >
        逐条处置候选
      </a-button>
    </div>
  </a-card>

  <!-- 巡查员验收与证据对照 -->
  <a-card>
    <h3 class="section-heading">维修前后证据对照与验收</h3>

    <div data-testid="accept-evidence-compare" class="evidence-compare-grid">
      <div class="evidence-column">
        <div class="evidence-col-title">巡查 / 报障前证据</div>
        <div v-if="preRepairEvidences.length === 0" class="evidence-empty">暂无巡查证据图</div>
        <div v-else class="evidence-thumb-list">
          <div v-for="ev in preRepairEvidences" :key="ev.id" class="evidence-thumb-card">
            <AuthImage :evidence-id="ev.id" variant="raw" :alt="`巡查原图 #${ev.id}`" aspect-ratio="4 / 3" />
            <div class="cell-sub" style="margin-top: 4px">
              {{ EVIDENCE_TYPE_LABELS[ev.evidence_type] ?? ev.evidence_type }} · #{{ ev.id }} · {{ formatDateTime(ev.created_at) }}
            </div>
            <AuthImage
              v-if="ev.annotated_url"
              :evidence-id="ev.id"
              variant="annotated"
              :alt="`AI 标注图 #${ev.id}`"
              aspect-ratio="4 / 3"
              style="margin-top: 6px"
            />
          </div>
        </div>
      </div>

      <div class="evidence-column">
        <div class="evidence-col-title">维修后 / 验收证据</div>
        <div v-if="postRepairEvidences.length === 0" class="evidence-empty">暂无维修后或验收照片</div>
        <div v-else class="evidence-thumb-list">
          <div v-for="ev in postRepairEvidences" :key="ev.id" class="evidence-thumb-card">
            <AuthImage :evidence-id="ev.id" variant="raw" :alt="`维修验收图 #${ev.id}`" aspect-ratio="4 / 3" />
            <div class="cell-sub" style="margin-top: 4px">
              {{ EVIDENCE_TYPE_LABELS[ev.evidence_type] ?? ev.evidence_type }} · #{{ ev.id }} · {{ formatDateTime(ev.created_at) }}
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 巡查员验收操作区 -->
    <div v-if="canAcceptTicket" class="acceptance-action-panel">
      <h4 class="sub-heading">巡查员现场验收结论</h4>

      <!-- 可选 1..10 张验收附图上传 -->
      <div class="upload-box">
        <label for="accept-photo-file-input" class="filter-label">上传验收照片 · {{ uploadLimits.limits ? `最多 ${uploadLimits.limits.max_files} 张，单张不超过 ${formatFileSize(uploadLimits.limits.max_file_bytes)}` : '正在获取上传限制' }}</label>
        <div style="display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 6px">
          <input
            id="accept-photo-file-input"
            ref="acceptFileInputRef"
            type="file"
            multiple
            accept="image/jpeg,image/png,image/webp"
            :disabled="!uploadLimits.canUpload || ticketWriteBlocked || acceptPreparing"
            @change="onAcceptanceFilesChange"
          />
          <a-button
            v-if="pendingAcceptFiles.length > 0"
            :disabled="acceptPhotoUploading || ticketWriteBlocked || acceptPreparing || !uploadLimits.canUpload"
            @click="handleManualUploadAcceptPhotos"
          >
            {{ acceptPhotoUploading ? '上传中...' : `立即上传 ${pendingAcceptFiles.length} 张` }}
          </a-button>
        </div>
        <div v-if="uploadedAcceptEvidenceIds.length > 0" class="hint-text" style="margin-top: 4px">
          本会话已上传待绑定验收照片 {{ uploadedAcceptEvidenceIds.length }} 张 · 页面刷新后暂存不保留；已上传文件在上方证据对照区查看，重新上传会新增附件
        </div>
        <div v-if="acceptPhotoError" class="tomori-field-error">{{ acceptPhotoError }}</div>
        <ul v-if="pendingAcceptFiles.length > 0" class="pending-file-list">
          <li v-for="(file, idx) in pendingAcceptFiles" :key="`${file.name}-${idx}`" class="pending-file-item">
            <span>{{ file.name }} · {{ formatFileSize(file.size) }}</span>
            <a-button :disabled="acceptPreparing" style="padding: 2px 8px; font-size: 12px" @click="removePendingAcceptFile(idx)">
              移除
            </a-button>
          </li>
        </ul>
      </div>

      <div class="accept-decision-buttons">
        <a-button
          data-testid="accept-pass-btn"
          :disabled="acceptPreparing"
          :type="acceptDecision === 'APPROVED' ? 'primary' : 'secondary'" status="success" :aria-pressed="acceptDecision === 'APPROVED'"
          @click="selectAcceptDecision('APPROVED')"
        >
          验收通过
        </a-button>
        <a-button
          data-testid="accept-reject-btn"
          :disabled="acceptPreparing"
          :type="acceptDecision === 'REJECTED' ? 'primary' : 'secondary'" status="danger" :aria-pressed="acceptDecision === 'REJECTED'"
          @click="selectAcceptDecision('REJECTED')"
        >
          驳回返修
        </a-button>
      </div>

      <a-alert
        v-if="acceptDecision === 'APPROVED'"
        type="warning"
        :closable="false"
        show-icon
        style="margin-top: 10px"
      >
        通过后工单将关闭，不可再次返修
      </a-alert>

      <label class="form-field" style="margin-top: 10px"><span class="filter-label">验收意见</span><a-textarea v-model="acceptComment" :disabled="acceptPreparing" :textarea-attrs="{ 'data-testid': 'accept-comment-input' }" placeholder="请输入验收意见" /></label>

      <div class="form-actions-row">
        <a-button
          data-testid="accept-submit-btn"
          type="primary"
          :disabled="!canSubmitAcceptance"
          @click="handleSubmitAcceptance"
        >
          {{ acceptSubmit.isSubmitting.value ? '提交中...' : '提交验收结论' }}
        </a-button>
      </div>
    </div>

    <!-- 驳回后同事务生成的返修单即时回显 -->
    <a-alert
      v-if="lastReworkCreated"
      data-testid="acceptance-rework-created"
      :data-round-no="String(lastReworkCreated.round_no)"
      type="warning"
      :closable="false"
      show-icon
      style="margin-top: 12px"
    >
      <template #title>
        已生成第 {{ lastReworkCreated.round_no }} 轮返修单 · {{ lastReworkCreated.rework_no }}
      </template>
      <div v-if="lastReworkCreated.requires_manual_review">
        已超返修轮次阈值，工单已进入等待管理员复核
      </div>
      <div v-else>
        已自动生成返修单，工单将重新进入派工
      </div>
    </a-alert>
  </a-card>
</template>
