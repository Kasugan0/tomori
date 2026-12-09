import type { Ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import { confirmAction } from '@/shared/confirm'
import { getTicketDetailApi } from '@/api/tickets'
import type { TicketAction } from '@/features/tickets/actions'
import {
  ACCEPTANCE_DECISION_LABELS,
  CANDIDATE_DECISION_LABELS,
  DISPATCH_MODE_LABELS,
  FAULT_TYPE_LABELS,
  PRIORITY_META,
  REVIEW_RESOLUTION_LABELS,
} from '@/shared/enums'
import { isApiError } from '@/shared/api'
import { formatFileSize } from '@/shared/format'
import type { FaultTicketDetailOut, FaultTicketOut } from '@/shared/types'
import { validateStaticImageFiles } from '@/shared/upload'
import type { useUploadLimitsStore } from '@/shared/uploadLimits'
import type { useErrorBannerStore } from '@/stores/errorBanner'
import type { useTicketsStore } from '@/stores/tickets'

export const INTENT_LABELS = {
  confirm: '确认工单',
  cancel: '撤销误报',
  regrade: '调整优先级',
  dispatch: '派工',
  reassign: '改派',
  acceptance: '验收',
  reviewResolve: '人工复核裁决',
} as const

type TicketIntent = NonNullable<ReturnType<typeof useTicketsStore>['ticketIntents'][number]>

export interface RetriedIntentSignal {
  seq: number
  kind: TicketIntent['kind']
  result: unknown
}

export interface EvidenceSubmission {
  id: number
  sessionCurrent: () => boolean
  viewCurrent: () => boolean
}

function unreachableIntent(intent: never): never {
  throw new Error(`未知工单操作：${String(intent)}`)
}

export function formatIntentSummary(intent: TicketIntent | undefined): string[] {
  if (!intent) return []
  const empty = (value: string | null | undefined) => value || '未填写'
  const ids = (values: readonly number[] | undefined) => values?.join('、') || '无'
  switch (intent.kind) {
    case 'dispatch':
      return [
        `维修员账号编号：${intent.payload.technician_account_id}；授权编号：${intent.payload.scope_authorization_id}`,
        `派工方式：${intent.payload.dispatch_mode ? DISPATCH_MODE_LABELS[intent.payload.dispatch_mode] : '未指定'}；备注：${empty(intent.payload.remark)}`,
      ]
    case 'reassign':
      return [
        `维修员账号编号：${intent.payload.technician_account_id}；授权编号：${intent.payload.scope_authorization_id}`,
        `升级改派：${intent.payload.escalate ? '是' : '否'}；原因：${intent.payload.reason}`,
      ]
    case 'acceptance':
      return [
        `验收结论：${ACCEPTANCE_DECISION_LABELS[intent.payload.decision]}；意见：${empty(intent.payload.comment)}`,
        `证据编号：${ids(intent.payload.evidence_ids)}`,
      ]
    case 'cancel':
      return [`撤销原因：${intent.payload}`]
    case 'regrade':
      return [`目标优先级：${PRIORITY_META[intent.payload.priority].label}；原因：${intent.payload.reason}`]
    case 'reviewResolve':
      return [
        `裁决：${REVIEW_RESOLUTION_LABELS[intent.payload.resolution]}；原因：${intent.payload.reason}`,
        `督促时间：${empty(intent.payload.urged_at)}；督促单位：${empty(intent.payload.urged_unit)}；证据编号：${ids(intent.payload.urge_evidence_ids)}`,
      ]
    case 'confirm':
      return [
        `故障类型：${FAULT_TYPE_LABELS[intent.payload.fault_type]}；优先级覆盖：${intent.payload.priority_override ? PRIORITY_META[intent.payload.priority_override].label : '未覆盖'}；安全标记：${intent.payload.safety_flag ? '是' : '否'}`,
        `标题：${empty(intent.payload.title)}；描述：${empty(intent.payload.description)}；人工说明：${empty(intent.payload.manual_note)}`,
        ...intent.payload.candidate_decisions.map((item) => `证据编号：${item.evidence_id}；候选编号：${item.candidate_id}；处置：${CANDIDATE_DECISION_LABELS[item.decision]}；故障类型：${item.fault_type ? FAULT_TYPE_LABELS[item.fault_type] : '未改判'}；人工说明：${empty(item.manual_note)}`),
      ]
  }
  return unreachableIntent(intent)
}

export function isTicketWriteBlocked(ticketsStore: ReturnType<typeof useTicketsStore>, id: number): boolean {
  return ticketsStore.operationStorageError || ticketsStore.staleTicketIds.includes(id) ||
    Boolean(ticketsStore.ticketIntents[id] || ticketsStore.recoverableOperations[id]) ||
    ticketsStore.checkingOperationIds.includes(id) || ticketsStore.writingTicketIds.includes(id)
}

export function uploadLimitError(uploadLimits: ReturnType<typeof useUploadLimitsStore>, files: File[]): string | null {
  const limits = uploadLimits.limits
  if (!uploadLimits.canUpload || !limits) return '无法获取上传限制，请重试后上传'
  if (files.length > limits.max_files) return `最多选择 ${limits.max_files} 张图片`
  if (files.some((file) => file.size > limits.max_file_bytes)) return `单张图片不能超过 ${formatFileSize(limits.max_file_bytes)}`
  return null
}

export async function confirmDialog(
  message: string,
  title: string,
  confirmButtonText = '确认',
  preserveAcceptedOnNavigation = false,
): Promise<boolean> {
  return confirmAction({
    title,
    content: message,
    okText: confirmButtonText,
    cancelText: '取消',
    ...(preserveAcceptedOnNavigation ? { preserveAcceptedOnNavigation } : {}),
  })
}

export function handleModalError(error: unknown): void {
  console.error('打开工单弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

export async function readSubmissionTicket(
  submission: EvidenceSubmission,
  ticketsStore: ReturnType<typeof useTicketsStore>,
  currentTicket: FaultTicketDetailOut | null,
): Promise<FaultTicketDetailOut | null> {
  if (!submission.sessionCurrent() || isTicketWriteBlocked(ticketsStore, submission.id)) return null
  if (submission.viewCurrent() && currentTicket) return currentTicket
  return getTicketDetailApi(submission.id, { metaFlags: { skipGlobalErrorBanner: true } })
}

export function allowsEvidenceSubmission(
  action: 'acceptance' | 'review-resolve',
  submission: EvidenceSubmission,
  original: FaultTicketDetailOut | null,
  ticketsStore: ReturnType<typeof useTicketsStore>,
  allowsTicketAction: (action: TicketAction, target: FaultTicketOut | null | undefined, now?: number) => boolean,
): boolean {
  return submission.sessionCurrent() && original?.id === submission.id &&
    !isTicketWriteBlocked(ticketsStore, submission.id) &&
    allowsTicketAction(action, original, Date.now())
}

export interface EvidenceUploadTarget {
  error: Ref<string | null>
  uploading: Ref<boolean>
  pending: Ref<File[]>
  input: Ref<HTMLInputElement | null>
  getSelectionVersion: () => number
}

export async function uploadTicketEvidenceFiles(
  submission: EvidenceSubmission,
  files: File[],
  purpose: 'acceptance' | 'urge',
  target: EvidenceUploadTarget,
  deps: {
    ticketsStore: ReturnType<typeof useTicketsStore>
    bannerStore: ReturnType<typeof useErrorBannerStore>
    getCurrentTicket: () => FaultTicketDetailOut | null
    allowsTicketAction: (action: TicketAction, target: FaultTicketOut | null | undefined, now?: number) => boolean
  },
): Promise<number[]> {
  const action = purpose === 'acceptance' ? 'acceptance' : 'review-resolve'
  const selection = target.getSelectionVersion()
  const ownsSelection = () => submission.viewCurrent() && selection === target.getSelectionVersion()
  if (submission.viewCurrent()) target.uploading.value = true
  try {
    const validation = await validateStaticImageFiles(files)
    if (!validation.valid) {
      if (ownsSelection()) target.error.value = validation.message || '图片校验未通过'
      return []
    }
    const original = await readSubmissionTicket(submission, deps.ticketsStore, deps.getCurrentTicket())
    if (!allowsEvidenceSubmission(action, submission, original, deps.ticketsStore, deps.allowsTicketAction)) return []
    const uploaded = await deps.ticketsStore.uploadEvidence(submission.id, files, 'ACCEPTANCE_PHOTO', purpose)
    if (!submission.sessionCurrent()) return []
    if (submission.viewCurrent()) {
      target.pending.value = target.pending.value.filter((file) => !files.includes(file))
      if (ownsSelection() && target.input.value) target.input.value.value = ''
    }
    return uploaded.map((ev) => ev.id)
  } catch (failure) {
    if (submission.viewCurrent() && isApiError(failure) && failure.httpStatus !== 401) {
      deps.bannerStore.showFromApiError(failure)
    }
    return []
  } finally {
    if (submission.viewCurrent()) target.uploading.value = false
  }
}
