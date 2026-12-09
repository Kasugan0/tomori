<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import AuthImage from '@/components/AuthImage.vue'
import { confirmAction } from '@/shared/confirm'
import { MANUAL_NOTE_REQUIRED_FAULT_TYPES, PRIORITY_META } from '@/shared/enums'
import { formatConfidence } from '@/shared/format'
import type { FaultCandidateResultOut, FaultType } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore, type FlattenedCandidateItem } from '@/stores/inspection'
import {
  bboxStyle,
  DISCLAIMER_TEXT,
  FAULT_TYPE_OPTIONS,
  getBboxBorderClass,
  getCandidateDisplayTitle,
  getCardBorderClass,
  getDecisionTagLabel,
  getReferenceTagLabel,
  QUALITY_GRADE_TEXT,
  SCENE_LIGHTING_TEXT,
} from '../inspectionHelpers'

const props = defineProps<{
  draftActionsLocked: boolean
  contextRevision: number
}>()

const authStore = useAuthStore()
const store = useInspectionStore()

const activeEvidenceIndex = ref(0)
const showAnnotatedImage = ref(false)
const editDialogVisible = ref(false)
const editingItem = ref<FlattenedCandidateItem | null>(null)
const editFaultType = ref<FaultType>('LAMP_OUT')
const editNote = ref('')

let viewActive = true
onBeforeUnmount(() => {
  viewActive = false
})

function captureContext() {
  const session = authStore.sessionGeneration
  return () => viewActive && session === authStore.sessionGeneration
}

watch(() => props.draftActionsLocked, (locked) => {
  if (locked) editDialogVisible.value = false
})

watch(() => authStore.sessionGeneration, () => {
  editDialogVisible.value = false
  editingItem.value = null
  editNote.value = ''
  activeEvidenceIndex.value = 0
  showAnnotatedImage.value = false
}, { flush: 'sync' })

watch(() => store.lightingPointId, () => {
  editDialogVisible.value = false
  editingItem.value = null
}, { flush: 'sync' })

const activeEvidence = computed(() => {
  return store.evidences[activeEvidenceIndex.value] ?? store.evidences[0] ?? null
})

const activeEvidenceResult = computed<FaultCandidateResultOut | null>(() => {
  const ev = activeEvidence.value
  if (!ev) return null
  if (ev.ai_result_json) return ev.ai_result_json
  if (ev.candidates) return ev as FaultCandidateResultOut
  return null
})

const activeImageWidth = computed<number>(
  () => activeEvidenceResult.value?.image_width || activeEvidence.value?.image_width || 16,
)

const activeImageHeight = computed<number>(
  () => activeEvidenceResult.value?.image_height || activeEvidence.value?.image_height || 9,
)

const activeOriginalUrl = computed<string | null>(
  () =>
    activeEvidenceResult.value?.original_image_url ??
    activeEvidence.value?.raw_url ??
    activeEvidence.value?.url ??
    null,
)

const activeAnnotatedUrl = computed<string | null>(
  () =>
    activeEvidenceResult.value?.annotated_image_url ??
    activeEvidence.value?.annotated_url ??
    null,
)

const effectiveShowAnnotated = computed<boolean>(
  () => showAnnotatedImage.value && Boolean(activeAnnotatedUrl.value),
)

const activeEvidenceCandidates = computed<FlattenedCandidateItem[]>(() =>
  store.flattenedCandidates.filter((item) => item.evidenceIndex === activeEvidenceIndex.value),
)

const activeEvidenceOverlayItems = computed<FlattenedCandidateItem[]>(() =>
  activeEvidenceCandidates.value.filter((item) => {
    if (!store.showReferenceBoxes && !item.candidate.is_fault_candidate) return false
    return true
  }),
)

const visibleCandidateCards = computed<FlattenedCandidateItem[]>(() => {
  if (store.showReferenceBoxes) return store.flattenedCandidates
  return store.flattenedCandidates.filter((item) => item.candidate.is_fault_candidate)
})

function confirmCandidate(item: FlattenedCandidateItem): void {
  if (props.draftActionsLocked || !item.candidate.is_fault_candidate || store.hasQualityFail) return
  store.decideCandidate(item.evidenceId, item.candidate.candidate_id, 'confirmed')
}

function openEditCandidate(item: FlattenedCandidateItem): void {
  if (props.draftActionsLocked || store.hasQualityFail) return
  editingItem.value = item
  editFaultType.value = item.editedFaultType ?? item.candidate.candidate_fault_type ?? 'OTHER'
  editNote.value = item.editedNote ?? ''
  editDialogVisible.value = true
}

function handleModalError(error: unknown): void {
  console.error('打开改判弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

function saveEditCandidate(): void {
  if (props.draftActionsLocked || !editingItem.value) return
  const trimmedNote = editNote.value.trim()
  if (MANUAL_NOTE_REQUIRED_FAULT_TYPES.includes(editFaultType.value) && !trimmedNote) {
    Message.warning('改判为闪烁或电气安全隐患时需填写改判说明')
    return
  }
  store.decideCandidate(
    editingItem.value.evidenceId,
    editingItem.value.candidate.candidate_id,
    'modified',
    editFaultType.value,
    trimmedNote || undefined,
  )
  if (trimmedNote) {
    store.manualNote = trimmedNote
  }
  if (!store.draftTicket) {
    store.manualMode = true
  }
  editDialogVisible.value = false
}

async function rejectCandidate(item: FlattenedCandidateItem): Promise<void> {
  if (props.draftActionsLocked || store.hasQualityFail) return
  const isCurrent = captureContext()
  const revision = props.contextRevision
  const confirmed = await confirmAction({
    title: '剔除候选确认',
    content: `确认剔除候选 #${item.flatIndex + 1}「${getCandidateDisplayTitle(item)}」，置信度 ${formatConfidence(item.candidate.fused_confidence)}？`,
    okText: '确认剔除',
    cancelText: '取消',
  })
  if (confirmed && isCurrent() && revision === props.contextRevision && !store.hasQualityFail && !props.draftActionsLocked) {
    store.decideCandidate(item.evidenceId, item.candidate.candidate_id, 'rejected')
  }
}

function resetViewer(): void {
  activeEvidenceIndex.value = 0
  showAnnotatedImage.value = false
}

defineExpose({ resetViewer })
</script>

<template>
  <!-- Step 3: 免责说明 + 多图叠加 + 候选卡片 -->
  <a-card v-if="!draftActionsLocked" class="inspection-section">
    <div class="section-head"><span class="step-index">03</span><div><h2 class="section-heading">核对影像与候选</h2><p>查看图片标记，对故障候选逐条确认、修改或剔除。</p></div></div>

    <!-- Always-visible non-collapsible AI safety disclaimers -->
    <a-alert
      data-testid="inspection-ai-disclaimer"
      :title="DISCLAIMER_TEXT"
      type="info"
      :closable="false"
      show-icon
      style="margin-bottom: 10px"
    />
    <div
      data-testid="inspection-ai-requires-confirmation"
      class="confirm-notice-bar"
    >
      请逐条确认故障候选。现场维修前须断电并完成电气安全检查。
    </div>

    <!-- Reference box toggle & disposition progress -->
    <div v-if="store.hasAnalyzed" class="toolbar-row">
      <a-checkbox v-model="store.showReferenceBoxes">显示夜间亮灯/白天灭灯参照框 · 共 {{ store.referenceCandidates.length }} 条</a-checkbox>

      <span class="hint-text">
        故障候选处置进度：<strong>{{ store.faultDisposedCount }} / {{ store.faultCandidates.length }}</strong>
      </span>
    </div>

    <div
      v-if="store.hasAnalyzed && store.flattenedCandidates.length === 0"
      data-testid="inspection-candidates-empty"
      class="notice-box notice-box--info"
    >
      未识别到路灯目标，请手动填报
    </div>

    <div
      v-if="store.isAllReferenceOrEmpty"
      data-testid="inspection-no-ticket-notice"
      class="notice-box notice-box--info"
    >
      本次识别共 {{ store.evidences.length }} 张，未发现故障候选，巡查影像已归档，未建故障单
    </div>

    <!-- Multi-image Evidence Switcher & Interactive bbox_norm Viewer -->
    <div v-if="activeEvidence" class="evidence-viewer-wrap">
      <div class="evidence-tabs">
        <a-button
          v-for="(ev, idx) in store.evidences"
          :key="ev.id || idx"
          :type="activeEvidenceIndex === idx ? 'primary' : 'secondary'"
          @click="activeEvidenceIndex = idx"
        >
          第 {{ idx + 1 }} 张
        </a-button>
      </div>

      <div class="evidence-meta-bar">
        <span v-if="activeEvidenceResult?.image_quality" class="hint-text">
          图像质量：<strong>{{ QUALITY_GRADE_TEXT[activeEvidenceResult.image_quality.quality_grade] }}</strong> ·
          场景光照：<strong>{{ SCENE_LIGHTING_TEXT[activeEvidenceResult.image_quality.scene_lighting] }}</strong> ·
          分辨率：{{ activeImageWidth }}×{{ activeImageHeight }}
        </span>
        <a-checkbox v-model="showAnnotatedImage" :disabled="!activeAnnotatedUrl">查看后端标注图</a-checkbox>
      </div>

      <a-alert
        v-if="activeEvidenceResult?.image_quality?.quality_grade === 'warn' && activeEvidenceResult.image_quality.warnings?.length"
        type="warning"
        :closable="false"
        show-icon
        style="margin-bottom: 10px"
        :title="`第 ${activeEvidenceIndex + 1} 张图像质量提示：${activeEvidenceResult.image_quality.warnings.join('；')}`"
      />

      <div class="bbox-canvas-container">
        <AuthImage
          :evidence-id="activeEvidence.id"
          :variant="effectiveShowAnnotated ? 'annotated' : 'raw'"
          :src="effectiveShowAnnotated ? activeAnnotatedUrl : activeOriginalUrl"
          :aspect-ratio="`${activeImageWidth} / ${activeImageHeight}`"
        >
          <template v-if="!effectiveShowAnnotated">
            <div
              v-for="item in activeEvidenceOverlayItems"
              :key="`box-${item.flatIndex}`"
              :data-testid="`inspection-candidate-bbox-${item.flatIndex}`"
              :data-is-fault-candidate="String(item.candidate.is_fault_candidate)"
              class="bbox-overlay-rect"
              :class="getBboxBorderClass(item)"
              :style="bboxStyle(item.candidate.bbox_norm)"
            >
              <span
                class="bbox-badge"
                :class="{ 'is-inside': item.candidate.bbox_norm[1] < 0.08 }"
              >
                #{{ item.flatIndex + 1 }} {{ getCandidateDisplayTitle(item) }}
              </span>
            </div>
          </template>
        </AuthImage>
      </div>

      <p
        v-if="store.flattenedCandidates.length > 0 && activeEvidenceCandidates.length === 0"
        class="hint-text"
        style="margin-top: 8px"
      >
        当前第 {{ activeEvidenceIndex + 1 }} 张图像未检出候选框，请切换上方其他图片标签查看。
      </p>
    </div>

    <!-- Candidate Review Cards -->
    <div data-testid="inspection-candidates-list" class="candidate-grid">
      <div
        v-for="item in visibleCandidateCards"
        :key="`${item.evidenceId}-${item.candidate.candidate_id}`"
        :data-testid="`inspection-candidate-item-${item.flatIndex}`"
        :data-is-fault-candidate="String(item.candidate.is_fault_candidate)"
        :data-fusion-status="item.candidate.opencv_roi_metrics.fusion_status"
        :data-decision="item.decision"
        class="candidate-card"
        :class="getCardBorderClass(item)"
      >
        <div class="candidate-header">
          <div class="candidate-title-wrap">
            <a-tag v-if="item.candidate.is_fault_candidate" color="red" size="small">故障候选</a-tag>
            <a-tag v-else color="gray" size="small">{{ getReferenceTagLabel(item) }}</a-tag>
            <span
              :data-testid="`inspection-candidate-label-${item.flatIndex}`"
              class="candidate-label-text"
            >
              #{{ item.flatIndex + 1 }} · {{ getCandidateDisplayTitle(item) }}
            </span>
          </div>

          <div class="confidence-wrap">
            <span class="confidence-prefix">置信度</span>
            <span
              :data-testid="`inspection-candidate-confidence-${item.flatIndex}`"
              class="confidence-text"
            >
              {{ formatConfidence(item.candidate.fused_confidence) }}
            </span>
          </div>
        </div>

        <div class="candidate-meta">
          <a-button type="text" size="small" @click="activeEvidenceIndex = item.evidenceIndex">第 {{ item.evidenceIndex + 1 }} 张图</a-button>
          <span>处置状态：<strong>{{ getDecisionTagLabel(item) }}</strong></span>
        </div>

        <p class="candidate-summary">{{ item.candidate.diagnostic_summary }}</p>

        <div class="candidate-severity-row">
          <span class="severity-hint-label">AI 建议优先级：</span>
          <a-tag v-if="item.candidate.suggested_severity_hint !== 'none'" :color="item.candidate.suggested_severity_hint === 'P1' ? 'red' : item.candidate.suggested_severity_hint === 'P2' ? 'orange' : item.candidate.suggested_severity_hint === 'P3' ? 'arcoblue' : 'gray'" size="small">
            {{ PRIORITY_META[item.candidate.suggested_severity_hint].label }}
          </a-tag>
          <a-tag v-else color="gray" size="small">无建议 · 参照/非故障</a-tag>
        </div>

        <a-alert
          v-if="item.candidate.opencv_roi_metrics.fusion_status === 'low_confidence_conflict'"
          :data-testid="`inspection-candidate-conflict-${item.flatIndex}`"
          type="warning"
          :closable="false"
          show-icon
          style="margin-bottom: 10px"
        >
          AI 判断存在物理矛盾，请重点复核
        </a-alert>

        <div class="candidate-actions">
          <a-button
            type="primary"
            :data-testid="`inspection-candidate-confirm-${item.flatIndex}`"
            :disabled="!item.candidate.is_fault_candidate || store.hasQualityFail"
            :title="item.candidate.is_fault_candidate ? '确认为故障' : '正常参照框请使用修改或剔除'"
            @click="confirmCandidate(item)"
          >
            确认故障
          </a-button>
          <a-button
            :data-testid="`inspection-candidate-edit-${item.flatIndex}`"
            :disabled="store.hasQualityFail"
            @click="openEditCandidate(item)"
          >
            修改判定
          </a-button>
          <a-button
            status="danger"
            :data-testid="`inspection-candidate-reject-${item.flatIndex}`"
            :disabled="store.hasQualityFail"
            @click="rejectCandidate(item)"
          >
            剔除
          </a-button>
        </div>
      </div>
    </div>
  </a-card>

  <!-- Edit candidate modal -->
  <AccessibleModal v-model:visible="editDialogVisible" title="修改 AI 候选判定" width="min(92vw, 420px)" :render-to-body="false" @error="handleModalError">
    <template #default="{ popupContainer }">
      <div style="display: flex; flex-direction: column; gap: 12px">
        <label>
          <div class="field-label">改判故障类型</div>
          <a-select v-model="editFaultType" :popup-container="popupContainer">
            <a-option v-for="opt in FAULT_TYPE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option>
          </a-select>
          <div
            v-if="MANUAL_NOTE_REQUIRED_FAULT_TYPES.includes(editFaultType)"
            class="hint-text"
            style="margin-top: 4px; color: var(--tomori-warning)"
          >
            改判为闪烁或电气隐患时需填写该候选的改判说明
          </div>
        </label>
        <label>
          <div class="field-label">改判说明</div>
          <a-textarea v-model="editNote" :textarea-attrs="{ maxlength: 512 }" placeholder="请输入改判说明" />
        </label>
      </div>
    </template>
    <template #footer>
      <a-button @click="editDialogVisible = false">取消</a-button>
      <a-button type="primary" @click="saveEditCandidate">保存改判</a-button>
    </template>
  </AccessibleModal>
</template>
