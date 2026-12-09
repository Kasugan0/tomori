<script setup lang="ts">
import StatusTag from '@/components/StatusTag.vue'
import {
  ACCEPTANCE_DECISION_LABELS,
  AUDIT_ACTION_LABELS,
  MATERIAL_UNIT_LABELS,
  REVIEW_RESOLUTION_LABELS,
  ROLE_LABELS,
  SAFETY_CHECKLIST_ITEMS,
} from '@/shared/enums'
import { formatDateTime } from '@/shared/format'
import type { FaultTicketDetailOut } from '@/shared/types'

defineProps<{
  ticket: FaultTicketDetailOut
}>()
</script>

<template>
  <div class="history-heading">
    <h2>处置历史</h2>
    <p>追溯返修、维修过程、派工验收与操作记录。</p>
  </div>
  <div class="detail-history-layout">
    <!-- 返修历史 -->
    <a-card>
      <h3 class="section-heading">返修历史 · {{ ticket.rework_orders.length }}</h3>
      <div data-testid="rework-history-list" class="rework-history-list">
        <div v-if="ticket.rework_orders.length === 0" class="evidence-empty">
          暂无返修记录
        </div>
        <div
          v-for="(rw, idx) in ticket.rework_orders"
          :key="rw.id"
          :data-testid="`rework-item-${idx}`"
          class="rework-item-card"
        >
          <div class="rework-item-head">
            <strong class="cell-mono">{{ rw.rework_no }}</strong>
            <span>第 {{ rw.round_no }} 轮</span>
            <StatusTag :status="rw.status" kind="rework" />
            <a-tag v-if="rw.requires_manual_review" size="small">人工复核记录</a-tag>
          </div>
          <div class="rework-item-reason">驳回原因：{{ rw.reject_reason }}</div>
          <div v-if="rw.manual_review_decision" class="cell-sub" style="margin-top: 4px">
            复核结论：{{ REVIEW_RESOLUTION_LABELS[rw.manual_review_decision] ?? rw.manual_review_decision }}
            <span v-if="rw.manual_review_note"> · {{ rw.manual_review_note }}</span>
            <span v-if="rw.manual_review_decided_at"> · {{ formatDateTime(rw.manual_review_decided_at) }}</span>
          </div>
        </div>
      </div>
    </a-card>

    <!-- 维修过程与安全检查记录汇总 -->
    <a-card>
      <h3 class="section-heading">维修过程与耗材记录 · {{ ticket.repair_processes.length }}</h3>
      <div v-if="ticket.repair_processes.length === 0" class="evidence-empty">
        暂无维修完工记录
      </div>
      <div v-else class="process-list">
        <div v-for="proc in ticket.repair_processes" :key="proc.id" class="process-card">
          <div class="process-header">
            <strong>维修记录 #{{ proc.id }}</strong>
            <a-tag :color="proc.electrical_safety_checked ? 'green' : 'red'" size="small">{{ proc.electrical_safety_checked ? '电气安全六件套已确认' : '未完成安全检查' }}</a-tag>
            <span class="cell-sub">到场：{{ formatDateTime(proc.arrived_at) }}</span>
          </div>
          <div class="safety-flags-row">
            <a-tag v-for="item in SAFETY_CHECKLIST_ITEMS" :key="item.key" :color="proc.safety_checklist_json?.[item.key] ? 'green' : 'gray'" size="small">{{ item.label }}</a-tag>
          </div>
          <div class="process-field"><strong>安全说明：</strong>{{ proc.safety_note }}</div>
          <div v-if="proc.root_cause" class="process-field"><strong>故障根因：</strong>{{ proc.root_cause }}</div>
          <div class="process-field"><strong>维修过程：</strong>{{ proc.repair_summary }}</div>
          <div v-if="proc.materials && proc.materials.length > 0" class="process-field">
            <strong>使用耗材：</strong>
            <span>
              {{
                proc.materials
                  .map((m) => `${m.material_name} · ${m.material_code} × ${m.quantity} ${MATERIAL_UNIT_LABELS[m.unit] ?? m.unit}`)
                  .join('；')
              }}
            </span>
          </div>
        </div>
      </div>
    </a-card>

    <!-- 派工记录与验收记录 -->
    <a-card>
      <h3 class="section-heading">派工与验收历史</h3>
      <div class="two-col-history">
        <div>
          <h4 class="sub-heading">派工记录 · {{ ticket.dispatches.length }}</h4>
          <div v-if="ticket.dispatches.length === 0" class="evidence-empty">暂无派工记录</div>
          <div v-for="d in ticket.dispatches" :key="d.id" class="history-item">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
              <span>
                派工 #{{ d.id }} · {{ d.technician_full_name || d.technician_username || `维修员#${d.technician_account_id}` }}
              </span>
              <StatusTag :status="d.status" kind="dispatch" />
            </div>
            <div class="cell-sub">
              派单：{{ formatDateTime(d.dispatched_at) }} · 接单截止：{{ formatDateTime(d.accept_deadline_at) }}
            </div>
            <div v-if="d.reject_reason" class="cell-sub" style="color: var(--tomori-danger)">
              拒单原因：{{ d.reject_reason }}
            </div>
            <div v-if="d.escalate_reason" class="cell-sub" style="color: var(--tomori-warning)">
              升级原因：{{ d.escalate_reason }}
            </div>
          </div>
        </div>

        <div>
          <h4 class="sub-heading">验收记录 · {{ ticket.acceptances.length }}</h4>
          <div v-if="ticket.acceptances.length === 0" class="evidence-empty">暂无验收记录</div>
          <div v-for="acc in ticket.acceptances" :key="acc.id" class="history-item">
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
              <span>验收 #{{ acc.id }}</span>
              <a-tag :color="acc.decision === 'APPROVED' ? 'green' : 'red'" size="small">{{ ACCEPTANCE_DECISION_LABELS[acc.decision] }}</a-tag>
            </div>
            <div class="cell-sub">时间：{{ formatDateTime(acc.accepted_at) }}</div>
            <div v-if="acc.comment" class="cell-sub">意见：{{ acc.comment }}</div>
          </div>
        </div>
      </div>
    </a-card>

    <!-- 操作审计时间线 -->
    <a-card>
      <h3 class="section-heading">操作审计时间线 · {{ ticket.timeline.length }}</h3>
      <div v-if="ticket.timeline.length === 0" class="evidence-empty">暂无审计记录</div>
      <div v-else class="timeline-list">
        <div v-for="entry in ticket.timeline" :key="entry.id" class="timeline-row">
          <div class="timeline-dot" />
          <div class="timeline-body">
            <div class="timeline-head">
              <strong>{{ AUDIT_ACTION_LABELS[entry.action] ?? entry.action }}</strong>
              <span class="cell-sub">
                {{ entry.actor_username || '系统' }}
                <span v-if="entry.actor_role_code">
                  · {{ ROLE_LABELS[entry.actor_role_code] }}
                </span>
              </span>
              <span class="cell-sub">{{ formatDateTime(entry.created_at) }}</span>
            </div>
          </div>
        </div>
      </div>
    </a-card>
  </div>
</template>
