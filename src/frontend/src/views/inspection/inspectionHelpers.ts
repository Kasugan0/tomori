import { FAULT_TYPE_LABELS } from '@/shared/enums'
import type {
  FaultType,
  QualityGrade,
  RawClass,
  SceneLightingHint,
} from '@/shared/types'
import type { FlattenedCandidateItem } from '@/stores/inspection'

export const DISCLAIMER_TEXT =
  'AI 生成故障候选，由巡查员逐条确认后提交工单。'

export const SCENE_LIGHTING_TEXT: Record<SceneLightingHint, string> = {
  auto: '自动测光',
  night: '夜间',
  twilight: '黄昏/黎明',
  day: '白天',
}

export const SCENE_LIGHTING_OPTIONS: ReadonlyArray<{ value: SceneLightingHint; label: string }> = (
  Object.keys(SCENE_LIGHTING_TEXT) as SceneLightingHint[]
).map((value) => ({ value, label: SCENE_LIGHTING_TEXT[value] }))

export const QUALITY_GRADE_TEXT: Record<QualityGrade, string> = {
  pass: '合格',
  warn: '待复核',
  fail: '不合格',
}

export const RAW_CLASS_TEXT: Record<RawClass, string> = {
  streetlight_on: '亮灯',
  streetlight_off: '灭灯',
  streetlight_damaged: '灯具破损',
  streetlight_occluded: '遮挡',
}

export const FAULT_TYPE_OPTIONS: ReadonlyArray<{ value: FaultType; label: string }> = (
  Object.keys(FAULT_TYPE_LABELS) as FaultType[]
).map((code) => ({
  value: code,
  label: FAULT_TYPE_LABELS[code],
}))

export function bboxStyle(bbox: [number, number, number, number]): Record<string, string> {
  const x1 = Math.max(0, Math.min(1, bbox[0]))
  const y1 = Math.max(0, Math.min(1, bbox[1]))
  const x2 = Math.max(x1, Math.min(1, bbox[2]))
  const y2 = Math.max(y1, Math.min(1, bbox[3]))
  return {
    left: `${x1 * 100}%`,
    top: `${y1 * 100}%`,
    width: `${(x2 - x1) * 100}%`,
    height: `${(y2 - y1) * 100}%`,
  }
}

export function getReferenceTagLabel(item: FlattenedCandidateItem): string {
  if (item.candidate.visual_signal_state === 'DAYTIME_UNPOWERED_EXPECTED') {
    return '白天正常灭灯参照 · 不生成故障'
  }
  return '正常亮灯参照 · 不生成故障'
}

export function getCandidateDisplayTitle(item: FlattenedCandidateItem): string {
  if (item.decision === 'modified' && item.editedFaultType) {
    return `${FAULT_TYPE_LABELS[item.editedFaultType]} · 已改判`
  }
  if (item.candidate.candidate_fault_type) {
    return FAULT_TYPE_LABELS[item.candidate.candidate_fault_type]
  }
  if (item.candidate.visual_signal_state === 'NORMAL_LIT') {
    return '正常亮灯'
  }
  if (item.candidate.visual_signal_state === 'DAYTIME_UNPOWERED_EXPECTED') {
    return '白天正常灭灯'
  }
  return RAW_CLASS_TEXT[item.candidate.raw_class]
}

export function getDecisionTagLabel(item: FlattenedCandidateItem): string {
  switch (item.decision) {
    case 'confirmed':
      return '已确认故障'
    case 'modified':
      return `已改判：${item.editedFaultType ? FAULT_TYPE_LABELS[item.editedFaultType] : ''}`
    case 'rejected':
      return '已剔除'
    default:
      return item.candidate.is_fault_candidate ? '待巡查员确认' : '正常参照 · 不生成故障'
  }
}

export function getCardBorderClass(item: FlattenedCandidateItem): string {
  if (!item.candidate.is_fault_candidate) return 'is-ref-card'
  if (
    item.candidate.opencv_roi_metrics.fusion_status === 'low_confidence_conflict' ||
    item.candidate.candidate_fault_type === 'OCCLUDED'
  ) {
    return 'is-warn-fault-card'
  }
  return 'is-fault-card'
}

export function getBboxBorderClass(item: FlattenedCandidateItem): string {
  if (!item.candidate.is_fault_candidate) return 'is-reference'
  if (
    item.candidate.opencv_roi_metrics.fusion_status === 'low_confidence_conflict' ||
    item.candidate.candidate_fault_type === 'OCCLUDED'
  ) {
    return 'is-fault-warn'
  }
  return 'is-fault'
}
