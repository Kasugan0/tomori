<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { confirmAction } from '@/shared/confirm'
import { getDispatchApi } from '@/api/dispatches'
import { getTicketDetailApi, uploadTicketEvidencesApi } from '@/api/tickets'
import AuthImage from '@/components/AuthImage.vue'
import PriorityTag from '@/components/PriorityTag.vue'
import StatusTag from '@/components/StatusTag.vue'
import { isApiError } from '@/shared/api'
import {
  FAULT_TYPE_LABELS,
  MATERIAL_UNITS,
  SAFETY_CHECKLIST_ITEMS,
} from '@/shared/enums'
import {
  formatDateTime,
  formatFileSize,
  formatOverdueDuration,
  formatRepairDeadline,
  isDeadlinePast,
} from '@/shared/format'
import { handleIdempotentError, useIdempotentSubmit } from '@/shared/idempotency'
import type {
  DispatchRecordOut,
  FaultTicketDetailOut,
  MaterialUnit,
  RepairProcessOut,
  SafetyChecklistPayload,
} from '@/shared/types'
import { validateStaticImageFiles } from '@/shared/upload'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { useDispatchesStore } from '@/stores/dispatches'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

interface MaterialDraftRow {
  material_code: string
  material_name: string
  quantity: number
  unit: MaterialUnit
}

const route = useRoute()
const router = useRouter()
const dispatchesStore = useDispatchesStore()
const auth = useAuthStore()
const bannerStore = useErrorBannerStore()
const uploadLimits = useUploadLimitsStore()

function loadUploadLimits(): void {
  void uploadLimits.load().catch(() => {})
}

onMounted(loadUploadLimits)
watch(() => auth.sessionGeneration, loadUploadLimits, { flush: 'post' })

const dispatchId = computed<number>(() => Number(route.params.dispatchId))
let contextVersion = 0
let detailVersion = 0
let fileVersion = 0
let disposed = false
const currentContext = () => contextVersion
const isCurrent = (context: number) => !disposed && context === contextVersion

const dispatch = ref<DispatchRecordOut | null>(null)
const ticketDetail = ref<FaultTicketDetailOut | null>(null)
const loading = ref(false)
const loadError = ref<string | null>(null)
const actionSuccessMessage = ref<string | null>(null)

// 接单 / 拒单
const acceptSubmit = useIdempotentSubmit()
const rejectSubmit = useIdempotentSubmit()
const rejectBoxVisible = ref(false)
const rejectReason = ref('')

// 到场打卡
const arrivedAt = ref<string | null>(null)

// 电气安全检查六件套（严禁默认勾选或批量全选）
const electricalSafetyChecked = ref(false)
const checklist = reactive<SafetyChecklistPayload>({
  power_isolated: false,
  voltage_verified_zero: false,
  insulation_intact: false,
  grounding_connected: false,
  ppe_worn: false,
})
const safetyNote = ref('')
const missingSafetyItems = ref<string[]>([])

// 维修过程与耗材
const rootCause = ref('')
const repairSummary = ref('')
const materials = ref<MaterialDraftRow[]>([])

// 维修照片上传（1..10 张 <= 15 MiB）
const pendingRepairFiles = ref<File[]>([])
const repairPhotoError = ref<string | null>(null)
const repairPhotoUploading = ref(false)
const repairFileInputRef = ref<HTMLInputElement | null>(null)

// 完工提交与异常升级
const completeSubmit = shallowRef(useIdempotentSubmit())
const escalateDialogVisible = ref(false)
const escalateReason = ref('')
const escalateSubmitting = ref(false)

const isAccepted = computed(() => dispatch.value?.status === 'ACCEPTED')

const existingProcess = computed<RepairProcessOut | null>(() => {
  const record = dispatch.value
  if (!record) return null
  return ticketDetail.value?.repair_processes.find(process => process.dispatch_record_id === record.id &&
    process.ticket_id === record.ticket_id && process.technician_account_id === record.technician_account_id) ?? null
})

const allFiveChecked = computed(() =>
  SAFETY_CHECKLIST_ITEMS.every((item) => checklist[item.key] === true),
)

function hasMaterialRowError(row: MaterialDraftRow): string | null {
  if (row.material_name.trim().length === 0) return '请填写材料名称'
  if (typeof row.quantity !== 'number' || !Number.isFinite(row.quantity) || row.quantity < 0) {
    return '耗材数量不能小于 0'
  }
  return null
}

const materialCode = (row: MaterialDraftRow, index: number) => row.material_code.trim() || `MAT-${index + 1}`

const hasDuplicateMaterialCodes = computed(() => {
  const seen = new Set<string>()
  for (const [index, row] of materials.value.entries()) {
    const code = materialCode(row, index)
    if (seen.has(code)) return true
    seen.add(code)
  }
  return false
})

const materialsValid = computed(() => {
  if (hasDuplicateMaterialCodes.value) return false
  return materials.value.every((row) => hasMaterialRowError(row) === null)
})

const canSubmitComplete = computed(() => {
  if (!isAccepted.value) return false
  if (!arrivedAt.value) return false
  if (!electricalSafetyChecked.value) return false
  if (!allFiveChecked.value) return false
  if (safetyNote.value.trim().length === 0) return false
  if (repairSummary.value.trim().length === 0) return false
  if (!materialsValid.value) return false
  if (repairPhotoUploading.value || completeSubmit.value.isSubmitting.value) return false
  return true
})

const completeDisabledReasons = computed<string[]>(() => {
  if (!isAccepted.value) return ['需先点击接单后方可提交完工']
  const reasons: string[] = []
  if (!arrivedAt.value) reasons.push('需先完成到场打卡')
  if (!electricalSafetyChecked.value) reasons.push('需勾选电气安全检查总开关')
  if (!allFiveChecked.value) reasons.push('需逐项勾选全部 5 项电气安全检查')
  if (safetyNote.value.trim().length === 0) reasons.push('需填写安全检查说明')
  if (repairSummary.value.trim().length === 0) reasons.push('需填写维修过程描述')
  if (!materialsValid.value) reasons.push('请修正耗材行名称/数量/重复编码')
  return reasons
})

const repairDeadline = computed(() => dispatch.value?.repair_deadline_at ?? ticketDetail.value?.repair_deadline_at)
const isAcceptOverdue = computed(() =>
  dispatch.value?.status === 'PENDING_ACCEPT' && isDeadlinePast(dispatch.value.accept_deadline_at),
)
const isRepairOverdue = computed(() =>
  (dispatch.value?.status === 'PENDING_ACCEPT' || dispatch.value?.status === 'ACCEPTED') &&
  isDeadlinePast(repairDeadline.value),
)
const isOverdue = computed(() => isAcceptOverdue.value || isRepairOverdue.value)

async function confirmDialog(
  message: string,
  title: string,
  confirmButtonText = '确认',
): Promise<boolean> {
  return confirmAction({ title, content: message, okText: confirmButtonText, cancelText: '取消' })
}

function handleModalError(error: unknown): void {
  console.error('打开升级弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

function resetLocalState(): void {
  loading.value = false
  repairPhotoUploading.value = false
  escalateSubmitting.value = false
  dispatch.value = null
  ticketDetail.value = null
  loadError.value = null
  actionSuccessMessage.value = null
  rejectBoxVisible.value = false
  rejectReason.value = ''
  arrivedAt.value = null
  electricalSafetyChecked.value = false
  checklist.power_isolated = false
  checklist.voltage_verified_zero = false
  checklist.insulation_intact = false
  checklist.grounding_connected = false
  checklist.ppe_worn = false
  safetyNote.value = ''
  missingSafetyItems.value = []
  rootCause.value = ''
  repairSummary.value = ''
  materials.value = []
  pendingRepairFiles.value = []
  repairPhotoError.value = null
  escalateDialogVisible.value = false
  escalateReason.value = ''
  acceptSubmit.resetKey()
  rejectSubmit.resetKey()
  completeSubmit.value = useIdempotentSubmit()
}

async function readRepairDetail(
  record: DispatchRecordOut,
  current: () => boolean,
): Promise<void> {
  const cached = dispatchesStore.myDispatches.find(item => item.id === record.id)
  const detail = await getTicketDetailApi(record.ticket_id)
  if (!current()) return
  const owned = detail.dispatches.find(item => item.id === record.id && item.ticket_id === detail.id &&
    item.technician_account_id === auth.account?.id)
  if (detail.id !== record.ticket_id || !owned) {
    dispatch.value = null
    ticketDetail.value = null
    loadError.value = '未找到对应的派工记录'
    return
  }
  dispatch.value = owned
  ticketDetail.value = detail
  loadError.value = null
  const index = dispatchesStore.myDispatches.findIndex(item => item.id === record.id)
  if (index < 0 && !cached) dispatchesStore.myDispatches.push(owned)
  else if (index >= 0 && dispatchesStore.myDispatches[index] === cached) dispatchesStore.myDispatches[index] = owned
}

async function loadDetail(): Promise<void> {
  const context = currentContext()
  const request = ++detailVersion
  const id = dispatchId.value
  const current = () => isCurrent(context) && request === detailVersion
  if (!Number.isFinite(id) || id <= 0) {
    loading.value = false
    loadError.value = '无效的派工编号'
    return
  }
  loading.value = true
  loadError.value = null
  let ticketLabel = ''
  try {
    const cached = dispatchesStore.myDispatches.find(item => item.id === id)
    const found = cached ?? await getDispatchApi(id)
    if (!current()) return
    if (found?.id !== id || !auth.account || found.technician_account_id !== auth.account.id) {
      dispatch.value = null
      ticketDetail.value = null
      loadError.value = '未找到对应的派工记录'
      return
    }
    ticketLabel = found.ticket_no ?? `工单 #${found.ticket_id}`
    await readRepairDetail(found, current)
  } catch (err: unknown) {
    if (current()) {
      if (!ticketLabel && isApiError(err) && err.httpStatus === 404) {
        loadError.value = '未找到对应的派工记录'
      } else {
        const reason = isApiError(err) ? err.error.message : ''
        loadError.value = [ticketLabel, reason || '加载维修详情失败'].filter(Boolean).join(' · ')
      }
    }
  } finally {
    if (current()) loading.value = false
  }
}

async function refreshAfterAction(context: number): Promise<void> {
  const record = dispatch.value
  if (!record || !isCurrent(context)) return
  const request = ++detailVersion
  loading.value = false
  try {
    await readRepairDetail(record, () => isCurrent(context) && request === detailVersion)
  } catch {
    // 刷新失败由全局错误横幅处理，保留写入成功状态。
  }
}

watch(() => dispatchesStore.lastCompletion, receipt => {
  if (!receipt || disposed || receipt.session !== auth.sessionGeneration || receipt.dispatch.id !== dispatchId.value) return
  if (receipt.dispatch.technician_account_id !== auth.account?.id || (dispatch.value && dispatch.value.ticket_id !== receipt.dispatch.ticket_id)) return
  dispatch.value = receipt.dispatch
  void refreshAfterAction(currentContext())
}, { flush: 'sync' })

watch(rejectReason, () => {
  if (!rejectSubmit.isSubmitting.value) rejectSubmit.resetKey()
})

watch(
  [
    arrivedAt,
    electricalSafetyChecked,
    () => checklist.power_isolated,
    () => checklist.voltage_verified_zero,
    () => checklist.insulation_intact,
    () => checklist.grounding_connected,
    () => checklist.ppe_worn,
    safetyNote,
    rootCause,
    repairSummary,
    materials,
  ],
  () => {
    if (!completeSubmit.value.isSubmitting.value) completeSubmit.value.resetKey()
  },
  { deep: true },
)

watch(electricalSafetyChecked, (checked) => {
  if (checked) {
    missingSafetyItems.value = missingSafetyItems.value.filter(
      (k) => k !== 'electrical_safety_checked',
    )
  }
})

watch(
  () => ({ ...checklist }),
  (val) => {
    missingSafetyItems.value = missingSafetyItems.value.filter(
      (k) => !(k in val) || !val[k as keyof SafetyChecklistPayload],
    )
  },
)

watch(safetyNote, (val) => {
  if (val.trim().length > 0) {
    missingSafetyItems.value = missingSafetyItems.value.filter((k) => k !== 'safety_note')
  }
})

watch(
  [() => route.params.dispatchId, () => auth.sessionGeneration],
  () => {
    contextVersion++
    detailVersion++
    fileVersion++
    resetLocalState()
    void loadDetail()
  },
  { immediate: true, flush: 'sync' },
)

onBeforeUnmount(() => { disposed = true; contextVersion++; detailVersion++; fileVersion++ })

async function handleAccept(): Promise<void> {
  const d = dispatch.value
  if (!d || d.status !== 'PENDING_ACCEPT') return
  const context = currentContext()
  bannerStore.clear()
  actionSuccessMessage.value = null
  try {
    const res = await acceptSubmit.run((key, onReplay) =>
      dispatchesStore.accept(d.id, key, onReplay),
    )
    if (!isCurrent(context)) return
    dispatch.value = res
    await refreshAfterAction(context)
    if (!isCurrent(context)) return
    actionSuccessMessage.value = '接单成功，工单已进入维修中（IN_REPAIR）'
  } catch (err: unknown) {
    if (isCurrent(context)) handleIdempotentError(err, acceptSubmit)
  }
}

async function handleReject(): Promise<void> {
  const d = dispatch.value
  if (!d || d.status !== 'PENDING_ACCEPT' || rejectReason.value.trim().length < 2) return
  const context = currentContext()
  const reason = rejectReason.value.trim()
  const ok = await confirmDialog(
    '是否确认拒单并将本单交回管理员处理？',
    '确认拒单',
    '确认拒单',
  )
  if (!ok || !isCurrent(context)) return

  bannerStore.clear()
  actionSuccessMessage.value = null
  try {
    const res = await rejectSubmit.run((key, onReplay) =>
      dispatchesStore.reject(d.id, reason, key, onReplay),
    )
    if (!isCurrent(context)) return
    dispatch.value = res
    rejectBoxVisible.value = false
    rejectReason.value = ''
    const previousDetail = ticketDetail.value
    await refreshAfterAction(context)
    if (!isCurrent(context)) return
    const status = res.ticket_status ?? (ticketDetail.value !== previousDetail ? ticketDetail.value?.status : undefined)
    if (status === 'PENDING_DISPATCH') actionSuccessMessage.value = '已拒单（REJECTED），工单已退回待派工'
    else if (status === 'MANUAL_REVIEW') actionSuccessMessage.value = '已拒单（REJECTED），工单已进入人工复核'
    else actionSuccessMessage.value = '已拒单（REJECTED）'
  } catch (err: unknown) {
    if (isCurrent(context)) handleIdempotentError(err, rejectSubmit)
  }
}

function handleArrivalCheckin(): void {
  if (!isAccepted.value) return
  if (!arrivedAt.value) {
    arrivedAt.value = new Date().toISOString()
  }
}

function addMaterial(): void {
  if (!isAccepted.value) return
  materials.value.push({
    material_code: '',
    material_name: '',
    quantity: 1,
    unit: 'PCS',
  })
}

function removeMaterial(idx: number): void {
  if (!isAccepted.value) return
  materials.value = materials.value.filter((_, i) => i !== idx)
}

function checkRepairFileLimits(files: File[]): boolean {
  const limits = uploadLimits.limits
  if (!uploadLimits.canUpload || !limits) return false
  if (files.length > limits.max_files) {
    repairPhotoError.value = `最多上传 ${limits.max_files} 张照片`
    return false
  }
  const oversized = files.find((file) => file.size > limits.max_file_bytes)
  if (oversized) {
    repairPhotoError.value = `${oversized.name} 超过单张 ${formatFileSize(limits.max_file_bytes)} 的限制`
    return false
  }
  return true
}

async function onRepairFilesChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const files = input?.files ? Array.from(input.files) : []
  repairPhotoError.value = null
  if (files.length === 0) return

  const context = currentContext()
  const version = ++fileVersion
  const combined = [...pendingRepairFiles.value, ...files]
  if (!checkRepairFileLimits(combined)) {
    if (input) input.value = ''
    return
  }
  const limits = uploadLimits.limits
  const validation = await validateStaticImageFiles(combined)
  if (!isCurrent(context) || version !== fileVersion || !uploadLimits.canUpload || limits !== uploadLimits.limits) return
  if (!validation.valid) {
    repairPhotoError.value = validation.message || '图片校验未通过'
    if (input) input.value = ''
    return
  }

  pendingRepairFiles.value = [...pendingRepairFiles.value, ...files]
  if (input) input.value = ''
}

function removePendingRepairFile(idx: number): void {
  fileVersion++
  pendingRepairFiles.value = pendingRepairFiles.value.filter((_, i) => i !== idx)
  repairPhotoError.value = null
}

function canContinueRepair(source: DispatchRecordOut, session: number): boolean {
  const record = dispatchesStore.myDispatches.find(item => item.id === source.id)
  return session === auth.sessionGeneration && record?.ticket_id === source.ticket_id && record.status === 'ACCEPTED' &&
    record.technician_account_id === source.technician_account_id
}

async function uploadPendingRepairPhotos(source: DispatchRecordOut, context: number, session: number): Promise<boolean> {
  const files = [...pendingRepairFiles.value]
  if (files.length === 0 || repairPhotoUploading.value || !checkRepairFileLimits(files)) return false
  const version = ++fileVersion
  repairPhotoUploading.value = true
  try {
    const validation = await validateStaticImageFiles(files)
    if (!canContinueRepair(source, session)) return false
    if (!validation.valid) {
      if (isCurrent(context) && version === fileVersion) repairPhotoError.value = validation.message || '图片校验未通过'
      return false
    }
    await uploadTicketEvidencesApi(source.ticket_id, files, 'REPAIR_PHOTO')
    if (session !== auth.sessionGeneration) return false
    if (isCurrent(context)) {
      pendingRepairFiles.value = pendingRepairFiles.value.filter(file => !files.includes(file))
      if (version === fileVersion && repairFileInputRef.value) repairFileInputRef.value.value = ''
    }
    return true
  } catch (error) {
    if (isCurrent(context) && session === auth.sessionGeneration && isApiError(error) && error.httpStatus !== 401) {
      bannerStore.showFromApiError(error)
    }
    return false
  } finally {
    if (isCurrent(context)) repairPhotoUploading.value = false
  }
}

async function handleManualUploadRepairPhotos(): Promise<void> {
  const source = dispatch.value
  if (!source || !isAccepted.value || pendingRepairFiles.value.length === 0) return
  const context = currentContext()
  const session = auth.sessionGeneration
  bannerStore.clear()
  try {
    if (!await uploadPendingRepairPhotos(source, context, session) || !isCurrent(context)) return
    await refreshAfterAction(context)
    if (isCurrent(context)) actionSuccessMessage.value = '维修照片上传成功'
  } catch {
    // 校验错误或全局横幅处理
  }
}

async function handleComplete(): Promise<void> {
  const source = dispatch.value
  if (!source || !canSubmitComplete.value || !arrivedAt.value) return
  const context = currentContext()
  const session = auth.sessionGeneration
  const submitter = completeSubmit.value
  const payload = {
    electrical_safety_checked: electricalSafetyChecked.value,
    safety_checklist: { ...checklist },
    safety_note: safetyNote.value.trim(),
    arrived_at: arrivedAt.value,
    root_cause: rootCause.value.trim() || null,
    repair_summary: repairSummary.value.trim(),
    materials: materials.value.map((mat, idx) => ({
      material_code: materialCode(mat, idx),
      material_name: mat.material_name.trim(),
      quantity: Number(mat.quantity),
      unit: mat.unit,
    })),
  }

  bannerStore.clear()
  actionSuccessMessage.value = null
  missingSafetyItems.value = []

  try {
    if (pendingRepairFiles.value.length > 0 && !await uploadPendingRepairPhotos(source, context, session)) return
    if (!canContinueRepair(source, session)) return
    const res = await submitter.run((key, onReplay) => dispatchesStore.complete(source.id, payload, key, onReplay))

    if (!isCurrent(context)) return
    actionSuccessMessage.value = `维修完工已提交（派工状态：${res.dispatch.status}，工单状态：${res.ticket.status}）`
  } catch (err: unknown) {
    if (!isCurrent(context)) return
    if (isApiError(err) && err.error.code === 'ELECTRICAL_SAFETY_CHECK_REQUIRED') {
      const rawMissing = err.error.details?.missing_items
      missingSafetyItems.value = Array.isArray(rawMissing) ? rawMissing.map(String) : []
    }
    handleIdempotentError(err, submitter)
  }
}

function openEscalateDialog(): void {
  if (!isAccepted.value) return
  escalateReason.value = ''
  escalateDialogVisible.value = true
}

async function handleEscalateSubmit(): Promise<void> {
  const d = dispatch.value
  if (!d || !isAccepted.value || escalateReason.value.trim().length === 0) return
  const context = currentContext()

  bannerStore.clear()
  actionSuccessMessage.value = null
  escalateSubmitting.value = true
  try {
    const res = await dispatchesStore.escalate(d.id, escalateReason.value.trim())
    if (!isCurrent(context)) return
    dispatch.value = res
    escalateDialogVisible.value = false
    escalateReason.value = ''
    await refreshAfterAction(context)
    if (!isCurrent(context)) return
    actionSuccessMessage.value = '已提交异常升级，工单已进入管理员人工复核（MANUAL_REVIEW）'
  } catch {
    // 全局错误横幅处理
  } finally {
    if (isCurrent(context)) escalateSubmitting.value = false
  }
}
</script>

<template>
  <div class="repair-detail-page workflow-page">
    <div class="tomori-page-header">
      <div class="page-heading-group">
        <a-button @click="router.push('/repairs')">
          返回维修待办
        </a-button>
        <h1 class="tomori-page-title">维修处置详情</h1>
      </div>
      <a-button :disabled="loading" @click="loadDetail">
        刷新
      </a-button>
    </div>

    <a-alert
      v-if="actionSuccessMessage"
      type="success"
      :closable="false"
      show-icon
      style="margin-bottom: 16px"
    >
      {{ actionSuccessMessage }}
    </a-alert>

    <a-card v-if="loading && !dispatch" class="state-box">正在加载维修任务（派工单 #{{ dispatchId }}）...</a-card>

    <a-card v-else-if="loadError" class="state-box">
      <div style="margin-bottom: 12px">{{ loadError }}</div>
      <a-button @click="loadDetail">重新加载</a-button>
    </a-card>

    <template v-else-if="dispatch">
      <!-- 派工与工单摘要 -->
      <a-card class="repair-overview" :class="{ 'is-overdue-card': isOverdue }">
        <div class="detail-header-row">
          <div class="detail-status-group">
            <strong class="cell-mono">{{ dispatch.ticket_no || ticketDetail?.ticket_no || `工单 #${dispatch.ticket_id}` }}</strong>
            <PriorityTag :priority="dispatch.ticket_priority ?? ticketDetail?.priority ?? null" />
            <StatusTag :status="dispatch.status" kind="dispatch" />
            <StatusTag v-if="ticketDetail" :status="ticketDetail.status" />
          </div>
          <span class="cell-sub">派工单 #{{ dispatch.id }}</span>
        </div>

        <h2 class="detail-title">{{ dispatch.ticket_title || ticketDetail?.title || '故障维修任务' }}</h2>
        <p v-if="ticketDetail?.description" class="detail-desc">{{ ticketDetail.description }}</p>

        <div class="repair-overview-layout">
          <div class="site-facts">
            <div class="meta-item location-item">
              <span class="meta-label">点位 / 区域</span>
              <span>
                {{ dispatch.point_name || ticketDetail?.point_name || dispatch.point_code || `点位 #${ticketDetail?.lighting_point_id ?? ''}` }}
                · {{ dispatch.region_name || ticketDetail?.region_name || `区域 #${dispatch.region_id}` }}
              </span>
            </div>
            <div class="meta-item">
              <span class="meta-label">故障类型</span>
              <span>{{ FAULT_TYPE_LABELS[dispatch.ticket_fault_type ?? ticketDetail?.fault_type ?? 'OTHER'] }}</span>
            </div>
          </div>
          <div class="deadline-facts">
            <div class="meta-item">
              <span class="meta-label">接单截止</span>
              <span :class="{ 'overdue-text': isAcceptOverdue }">
                {{ formatDateTime(dispatch.accept_deadline_at) }}
                <span v-if="isAcceptOverdue && dispatch.accept_deadline_at">
                  （{{ formatOverdueDuration(dispatch.accept_deadline_at) }}）
                </span>
              </span>
            </div>
            <div class="meta-item">
              <span class="meta-label">维修截止时间</span>
              <span :class="{ 'overdue-text': isRepairOverdue }">
                {{ formatRepairDeadline(repairDeadline, dispatch.ticket_status ?? ticketDetail?.status) }}
                <span v-if="isRepairOverdue && repairDeadline">
                  （{{ formatOverdueDuration(repairDeadline) }}）
                </span>
              </span>
            </div>
          </div>
        </div>
      </a-card>

      <div class="repair-workspace">
        <div class="repair-steps">
          <div class="workspace-heading">
            <h2>现场处置</h2>
            <p>依次完成到场登记、安全核验和维修记录，提交后进入验收。</p>
          </div>
          <!-- 接单 / 拒单操作区（PENDING_ACCEPT） -->
          <a-card v-if="dispatch.status === 'PENDING_ACCEPT'">
            <h3 class="section-heading">待接单处置</h3>
            <div class="action-buttons-row">
              <a-button
                
                data-testid="repair-accept-btn"
                class="action-touch-btn" type="primary"
                :disabled="acceptSubmit.isSubmitting.value || rejectSubmit.isSubmitting.value"
                @click="handleAccept"
              >
                {{ acceptSubmit.isSubmitting.value ? '接单中...' : '确认接单' }}
              </a-button>
              <a-button
                
                data-testid="repair-reject-btn"
                class="action-touch-btn" status="danger"
                :disabled="acceptSubmit.isSubmitting.value || rejectSubmit.isSubmitting.value"
                @click="rejectBoxVisible = !rejectBoxVisible"
              >
                拒单退回
              </a-button>
            </div>

            <div v-if="rejectBoxVisible" class="reject-panel">
              <label><span class="meta-label">拒单原因（至少 2 个字，必填）</span><a-textarea v-model="rejectReason" :textarea-attrs="{ 'data-testid': 'repair-reject-reason-input' }" placeholder="请填写拒单原因（必填）" /></label>
              <div
                v-if="rejectReason.trim().length === 1"
                class="tomori-field-error"
              >
                拒单原因至少需要 2 个字符
              </div>
              <div style="margin-top: 10px">
                <a-button
                  
                  data-testid="repair-reject-confirm-btn"
                  class="action-touch-btn" status="danger"
                  :disabled="rejectReason.trim().length < 2 || rejectSubmit.isSubmitting.value"
                  @click="handleReject"
                >
                  {{ rejectSubmit.isSubmitting.value ? '提交拒单...' : '确认拒单' }}
                </a-button>
              </div>
            </div>
          </a-card>

          <!-- 到场打卡 -->
          <a-card>
            <div class="checkin-row">
              <div>
                <h3 class="section-heading" style="margin-bottom: 4px">步骤 1：到场打卡</h3>
                <div class="cell-sub">
                  <template v-if="arrivedAt">
                    已登记到场时间：<strong>{{ formatDateTime(arrivedAt) }}</strong>
                  </template>
                  <template v-else-if="existingProcess">
                    历史到场时间：{{ formatDateTime(existingProcess.arrived_at) }}
                  </template>
                  <template v-else>
                    接单后抵达照明点位请先打卡记录到场时间
                  </template>
                </div>
              </div>
              <a-button
                
                data-testid="repair-arrival-checkin-btn"
                class="action-touch-btn" type="primary"
                :disabled="dispatch.status !== 'ACCEPTED'"
                @click="handleArrivalCheckin"
              >
                {{ arrivedAt ? '已到场打卡' : '到场打卡' }}
              </a-button>
            </div>
          </a-card>

          <!-- 电气安全检查六件套硬门禁 -->
          <a-card data-testid="repair-safety-block" class="safety-card">
            <template #title>
              <h3 class="section-heading">
                步骤 2：现场断电与电气安全检查确认（必填硬门禁）
              </h3>
            </template>

            <a-alert type="warning" :closable="false" show-icon style="margin-bottom: 14px">
              AI 识别不能替代现场断电与电气安全检查，必须逐项人工确认
            </a-alert>

            <div class="safety-review-grid">
              <div class="safety-checklist">
                <!-- 总开关 -->
                <div
                  class="safety-master-row"
                  :class="{ 'is-missing-error': missingSafetyItems.includes('electrical_safety_checked') }"
                >
                  <a-checkbox v-model="electricalSafetyChecked" data-testid="repair-safety-checkbox" :disabled="!isAccepted"><strong>已完成现场断电隔离与安全准备（勾选后方可逐项核验下列 5 项）</strong></a-checkbox>
                </div>

                <!-- 5 项逐条核验 -->
                <div class="safety-items-list">
                  <div
                    v-for="item in SAFETY_CHECKLIST_ITEMS"
                    :key="item.key"
                    class="safety-item-row"
                    :class="{ 'is-missing-error': missingSafetyItems.includes(item.key) }"
                  >
                    <a-checkbox v-model="checklist[item.key]" :data-testid="item.testid" :disabled="!isAccepted || !electricalSafetyChecked">{{ item.label }}</a-checkbox>
                  </div>
                </div>
              </div>

              <!-- 安全检查说明 -->
              <div
                class="safety-note-wrap"
                :class="{ 'is-missing-error': missingSafetyItems.includes('safety_note') }"
              >
                <label><span class="meta-label">现场断电与验电安全说明（必填）</span><a-textarea v-model="safetyNote" :textarea-attrs="{ 'data-testid': 'repair-safety-note-input' }" :disabled="!isAccepted" placeholder="现场断电与验电安全说明（必填）" /></label>
              </div>
            </div>
          </a-card>

          <!-- 维修过程、耗材与完工照片 -->
          <a-card>
            <h3 class="section-heading">步骤 3：维修处置、耗材与现场完工照片</h3>

            <div class="repair-description-grid">
              <div class="form-field">
                <label><span class="meta-label">故障根因（可选）</span><a-input v-model="rootCause" :input-attrs="{ 'data-testid': 'repair-root-cause-input' }" :disabled="!isAccepted" placeholder="故障根因（如：驱动电源烧毁）" /></label>
              </div>

              <div class="form-field" style="margin-top: 12px">
                <label><span class="meta-label">维修过程与处置描述（必填）</span><a-textarea v-model="repairSummary" :textarea-attrs="{ 'data-testid': 'repair-process-note-input' }" :disabled="!isAccepted" placeholder="维修过程与处置描述（必填）" /></label>
              </div>
            </div>

            <!-- 耗材明细 -->
            <div class="materials-block">
              <div class="materials-head">
                <span class="materials-title">
                  耗材使用明细（数量必须 ≥ 0）
                </span>
                <a-button
                  
                  data-testid="repair-material-add-btn"
                  
                  style="padding: 6px 12px; font-size: 13px"
                  :disabled="!isAccepted"
                  @click="addMaterial"
                >
                  + 添加耗材
                </a-button>
              </div>

              <div v-if="hasDuplicateMaterialCodes" class="tomori-field-error">
                同一维修单内的耗材编码（包括自动生成编码）不能重复
              </div>

              <div v-if="materials.length === 0" class="cell-sub" style="margin-top: 6px">
                如本次维修未使用耗材，可直接留空；如需登记请点击「添加耗材」。
              </div>

              <div v-for="(mat, idx) in materials" :key="idx" class="material-row-card">
                <div class="material-row-grid">
                  <div class="form-field">
                    <label><span class="meta-label">耗材编码（可选）</span><a-input v-model="mat.material_code" :input-attrs="{ 'data-testid': `repair-material-code-${idx}` }" :disabled="!isAccepted" placeholder="编码(如 LED-DRV-150)" /></label>
                  </div>

                  <div class="form-field">
                    <label><span class="meta-label">材料名称（必填）</span><a-input v-model="mat.material_name" :input-attrs="{ 'data-testid': `repair-material-name-${idx}` }" :disabled="!isAccepted" placeholder="材料名称" /></label>
                  </div>

                  <div class="form-field">
                    <label><span class="meta-label">数量（≥ 0）</span><a-input :model-value="Number.isNaN(mat.quantity) ? '' : String(mat.quantity)" :input-attrs="{ type: 'number', min: 0, step: 0.01, 'data-testid': `repair-material-qty-${idx}` }" :disabled="!isAccepted" @input="(value: string) => { mat.quantity = value.trim() ? Number(value) : NaN }" /></label>
                  </div>

                  <div class="form-field">
                    <label><span class="meta-label">单位</span><a-select v-model="mat.unit" :data-testid="`repair-material-unit-${idx}`" :disabled="!isAccepted"><a-option v-for="u in MATERIAL_UNITS" :key="u.value" :value="u.value">{{ u.label }}</a-option></a-select></label>
                  </div>

                  <div class="material-remove-wrap">
                    <a-button
                      
                      :data-testid="`repair-material-remove-${idx}`"
                      status="danger"
                      style="padding: 8px 12px"
                      :disabled="!isAccepted"
                      @click="removeMaterial(idx)"
                    >
                      删除
                    </a-button>
                  </div>
                </div>
                <div v-if="hasMaterialRowError(mat)" class="tomori-field-error">
                  {{ hasMaterialRowError(mat) }}
                </div>
              </div>
            </div>

            <!-- 维修后照片上传 -->
            <div class="upload-box">
              <label for="repair-photo-file-input" class="meta-label">可选上传维修完工照片（静态 JPEG/PNG/WebP<span v-if="uploadLimits.limits">，最多 {{ uploadLimits.limits.max_files }} 张，单张 ≤ {{ formatFileSize(uploadLimits.limits.max_file_bytes) }}</span>）</label>
              <div v-if="uploadLimits.status === 'loading' || uploadLimits.status === 'idle'" class="cell-sub">正在加载照片上传限制…</div>
              <div v-else-if="uploadLimits.status === 'error'" class="tomori-field-error">
                照片上传限制加载失败，请重试
                <a-button @click="loadUploadLimits">重试</a-button>
              </div>
              <div style="display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 6px">
                <input
                  id="repair-photo-file-input"
                  ref="repairFileInputRef"
                  type="file"
                  multiple
                  accept="image/jpeg,image/png,image/webp"
                  :disabled="!isAccepted || repairPhotoUploading || !uploadLimits.canUpload"
                  @change="onRepairFilesChange"
                />
                <a-button
                  v-if="pendingRepairFiles.length > 0"
                  
                  
                  :disabled="!isAccepted || repairPhotoUploading || !uploadLimits.canUpload"
                  @click="handleManualUploadRepairPhotos"
                >
                  {{ repairPhotoUploading ? '上传中...' : `上传维修照片 (${pendingRepairFiles.length} 张)` }}
                </a-button>
              </div>
              <div v-if="repairPhotoError" class="tomori-field-error">{{ repairPhotoError }}</div>
              <ul v-if="pendingRepairFiles.length > 0" class="pending-file-list">
                <li v-for="(file, idx) in pendingRepairFiles" :key="`${file.name}-${idx}`" class="pending-file-item">
                  <span>{{ file.name }}（{{ formatFileSize(file.size) }}）</span>
                  <a-button
                    
                    
                    style="padding: 2px 8px; font-size: 12px"
                    :disabled="!isAccepted || repairPhotoUploading"
                    @click="removePendingRepairFile(idx)"
                  >
                    移除
                  </a-button>
                </li>
              </ul>
            </div>

            <!-- 硬门禁提交与异常升级 -->
            <div v-if="completeDisabledReasons.length > 0 && isAccepted" class="gate-hints-box">
              待满足以下门禁条件后方可提交完工：{{ completeDisabledReasons.join('；') }}
            </div>

            <div class="submit-footer-bar">
              <a-button
                
                data-testid="repair-complete-submit-btn"
                class="action-touch-btn" type="primary" status="success"
                :disabled="!canSubmitComplete"
                @click="handleComplete"
              >
                {{ completeSubmit.isSubmitting.value ? '提交完工中...' : '提交维修完工（进入待验收）' }}
              </a-button>
              <a-button
                
                data-testid="repair-escalate-btn"
                class="action-touch-btn" status="warning"
                :disabled="!isAccepted"
                @click="openEscalateDialog"
              >
                无法现场处置 / 异常升级
              </a-button>
            </div>
          </a-card>
        </div>
        <aside class="repair-reference">
          <!-- 巡查报障现场照片参照 -->
          <a-card v-if="ticketDetail && ticketDetail.evidences.length > 0" class="ref-evidences">
            <h3 class="section-heading">现场报障影像参照</h3>
            <div class="ref-evidences-grid">
              <div v-for="ev in ticketDetail.evidences" :key="ev.id" class="ref-evidence-item">
                <AuthImage :evidence-id="ev.id" variant="raw" :alt="`现场照片 #${ev.id}`" aspect-ratio="4 / 3" />
              </div>
            </div>
          </a-card>
          <!-- 已提交完工记录回显 -->
          <a-card v-if="existingProcess">
            <h3 class="section-heading">本次完工记录（#{{ existingProcess.id }}）</h3>
            <div class="meta-grid">
              <div class="meta-item">
                <span class="meta-label">到场时间</span>
                <span>{{ formatDateTime(existingProcess.arrived_at) }}</span>
              </div>
              <div class="meta-item">
                <span class="meta-label">电气安全核验</span>
                <span>{{ existingProcess.electrical_safety_checked ? '全部 6 件套已确认' : '未完成' }}</span>
              </div>
              <div class="meta-item">
                <span class="meta-label">安全说明</span>
                <span>{{ existingProcess.safety_note }}</span>
              </div>
              <div v-if="existingProcess.root_cause" class="meta-item">
                <span class="meta-label">故障根因</span>
                <span>{{ existingProcess.root_cause }}</span>
              </div>
              <div class="meta-item">
                <span class="meta-label">维修总结</span>
                <span>{{ existingProcess.repair_summary }}</span>
              </div>
            </div>
          </a-card>
        </aside>
      </div>

      <!-- 异常升级弹窗 -->
      <AccessibleModal v-model:visible="escalateDialogVisible" title="异常升级（转管理员人工复核）" width="440px" :render-to-body="false" :mask-closable="!escalateSubmitting" :esc-to-close="!escalateSubmitting" :closable="!escalateSubmitting" @error="handleModalError">
        <a-alert type="warning" :closable="false" show-icon style="margin-bottom: 12px">
          提交后本派工单将标记为 ESCALATED，工单进入 MANUAL_REVIEW 由管理员裁决。
        </a-alert>
        <div class="form-field">
          <label><span class="meta-label">异常升级原因（必填）</span><a-textarea v-model="escalateReason" :disabled="escalateSubmitting" placeholder="请说明无法安全作业、缺特种备件或需封路停电等具体原因" /></label>
        </div>
        <template #footer>
          <a-button :disabled="escalateSubmitting" @click="escalateDialogVisible = false">取消</a-button>
          <a-button status="warning" :loading="escalateSubmitting" :disabled="escalateReason.trim().length === 0 || escalateSubmitting" @click="handleEscalateSubmit">{{ escalateSubmitting ? '提交中...' : '确认异常升级' }}</a-button>
        </template>
      </AccessibleModal>
    </template>
  </div>
</template>

<style scoped>
.repair-detail-page {
  display: flex;
  flex-direction: column;
  gap: 24px;
  min-width: 0;
  overflow-wrap: anywhere;
}

.repair-detail-page .tomori-page-header { margin-bottom: 0; }
.repair-detail-page :deep(.arco-card) { min-width: 0; }
.repair-detail-page .tomori-page-title { font-size: 20px; font-weight: 500; }
.page-heading-group,
.detail-header-row,
.detail-status-group,
.action-buttons-row,
.checkin-row,
.materials-head,
.submit-footer-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
.page-heading-group { gap: 16px; }
.detail-header-row { justify-content: space-between; gap: 16px; margin-bottom: 16px; }
.detail-header-row .cell-mono { font-size: 16px; font-weight: 500; }
.detail-title { margin: 0 0 8px; font-size: 20px; line-height: 1.4; font-weight: 500; }
.detail-desc { max-width: 80ch; margin: 0 0 24px; color: var(--tomori-text-secondary); font-size: 14px; line-height: 1.7; }
.is-overdue-card { border-left: 3px solid var(--tomori-danger); }

.repair-overview-layout { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 24px; padding-top: 24px; border-top: 1px solid var(--tomori-border); }
.site-facts { display: grid; align-content: start; gap: 16px; min-width: 0; }
.deadline-facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 16px; min-width: 0; padding: 16px; background: var(--tomori-surface-muted); border-left: 2px solid var(--tomori-border); }
.meta-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr)); gap: 16px 24px; font-size: 14px; }
.meta-item,
.form-field { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.meta-label { color: var(--tomori-text-secondary); font-size: 14px; line-height: 1.5; }
.location-item > span:last-child { font-size: 16px; font-weight: 500; }
.overdue-text { color: var(--tomori-danger); font-weight: 500; }

.repair-workspace { display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; gap: 24px; }
.repair-steps,
.repair-reference { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
.repair-reference:empty { display: none; }
.workspace-heading h2 { margin: 0; font-size: 16px; line-height: 1.5; font-weight: 500; }
.workspace-heading p { margin: 4px 0 0; color: var(--tomori-text-muted); font-size: 14px; }
.section-heading { margin: 0 0 16px; font-size: 16px; line-height: 1.5; font-weight: 500; }
.ref-evidences-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 180px), 1fr)); gap: 16px; }
.ref-evidence-item { min-width: 0; }
.action-buttons-row { gap: 8px; }
.reject-panel { display: flex; flex-direction: column; gap: 8px; margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--tomori-border); }
.checkin-row { justify-content: space-between; gap: 16px; }

.safety-card { min-width: 0; border: 1px solid var(--tomori-border); border-radius: 4px; box-shadow: none; overflow: visible; }
.safety-card :deep(.arco-card-header) { padding: 16px 24px; background: var(--tomori-surface-muted); border-bottom: 1px solid var(--tomori-border); }
.safety-card :deep(.arco-card-body) { padding: 24px; }
.safety-card .section-heading { margin: 0; }
.safety-review-grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 24px; }
.safety-checklist { min-width: 0; }
.safety-master-row { margin-bottom: 8px; padding: 12px 16px; border-left: 3px solid var(--tomori-warning); border-radius: 4px; background: #fff7e8; }
.safety-items-list { display: flex; flex-direction: column; gap: 0; }
.safety-item-row { padding: 4px 0; border-bottom: 1px solid var(--tomori-border); }
.safety-item-row:last-child { border-bottom: 0; }
.safety-card :deep(.arco-checkbox) { width: 100%; min-height: 44px; align-items: flex-start; padding: 8px 0; }
.safety-note-wrap { display: flex; flex-direction: column; gap: 8px; padding: 16px; border: 1px solid var(--tomori-border); border-radius: 4px; background: var(--tomori-surface-muted); }
.safety-note-wrap :deep(.arco-textarea) { min-height: 128px; }
.is-missing-error { outline: 1px solid var(--tomori-danger); outline-offset: -1px; background: #ffece8; }
.repair-description-grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; }

.materials-block { margin-top: 24px; border-top: 1px solid var(--tomori-border); }
.materials-head { justify-content: space-between; gap: 16px; padding: 12px 16px; background: var(--tomori-bg); }
.materials-title { color: var(--tomori-text); font-size: 14px; font-weight: 500; }
.material-row-card { margin-top: 0; padding: 16px 0; border-bottom: 1px solid var(--tomori-border); }
.material-row-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 160px), 1fr)); gap: 16px; align-items: end; min-width: 0; }
.material-remove-wrap { display: flex; align-items: flex-end; justify-content: flex-end; }
.upload-box { margin-top: 24px; padding: 16px; border: 1px dashed #c9cdd4; border-radius: 4px; background: var(--tomori-surface-muted); }
.upload-box:focus-within { border-color: var(--tomori-primary); }
.pending-file-list { display: flex; flex-direction: column; gap: 8px; padding: 0; margin: 12px 0 0; list-style: none; }
.pending-file-item { display: flex; justify-content: space-between; align-items: center; gap: 16px; min-width: 0; font-size: 14px; }
.pending-file-item > span { min-width: 0; flex: 1; }
.pending-file-item > button { flex-shrink: 0; }
.gate-hints-box { margin-top: 16px; padding: 12px 16px; border-left: 3px solid var(--tomori-warning); border-radius: 4px; background: #fff7e8; color: var(--tomori-warning); font-size: 14px; line-height: 1.7; }
.submit-footer-bar { margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--tomori-border); gap: 8px; }
.cell-mono { font-variant-numeric: tabular-nums; }
.cell-sub { font-size: 12px; color: var(--tomori-text-muted); line-height: 1.6; }
.repair-detail-page strong { font-weight: 500; }

.repair-detail-page :deep(.arco-btn) { min-height: 40px; white-space: normal; line-height: 1.5; }
.repair-detail-page :deep(.arco-input-wrapper),
.repair-detail-page :deep(.arco-select-view) { min-height: 40px; }
.repair-detail-page input[type='file'] { width: 100%; max-width: 100%; min-height: 40px; font: inherit; color: var(--tomori-text-secondary); }
.repair-detail-page input[type='file']::file-selector-button { min-height: 40px; margin-right: 12px; padding: 8px 12px; border: 1px solid #c9cdd4; border-radius: 4px; background: var(--tomori-surface); color: var(--tomori-text); font: inherit; cursor: pointer; }
.repair-detail-page :deep(.arco-alert) { min-width: 0; }
.state-box { padding: 32px 24px; text-align: center; color: var(--tomori-text-secondary); }

@media (min-width: 1200px) {
  .repair-workspace:has(.repair-reference > .arco-card) { grid-template-columns: minmax(0, 1fr) 304px; }
}

@media (min-width: 1600px) {
  .safety-review-grid { grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr); }
  .repair-description-grid { grid-template-columns: minmax(0, 1fr) minmax(0, 1.5fr); align-items: start; }
  .repair-description-grid > .form-field { margin-top: 0 !important; }
}

@media (min-width: 768px) and (max-width: 1199px) {
  .repair-reference { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); align-items: start; }
}

@media (max-width: 767px) {
  .repair-detail-page { gap: 16px; }
  .repair-detail-page :deep(.arco-card-body) { padding: 16px; }
  .safety-card :deep(.arco-card-header) { padding: 16px; }
  .repair-detail-page .tomori-page-header { align-items: flex-start; }
  .page-heading-group { align-items: flex-start; gap: 8px; }
  .repair-overview-layout { grid-template-columns: minmax(0, 1fr); gap: 16px; padding-top: 16px; }
  .repair-workspace { gap: 24px; }
  .safety-review-grid { gap: 16px; }
  .material-row-grid { grid-template-columns: minmax(0, 1fr); }
  .action-buttons-row > button,
  .submit-footer-bar > button { flex: 1 1 auto; }
  .checkin-row > button { width: 100%; }
  .repair-detail-page :deep(.arco-btn),
  .repair-detail-page :deep(.arco-select-view),
  .repair-detail-page input[type='file'],
  .repair-detail-page input[type='file']::file-selector-button { min-height: 44px; }
}
</style>
