<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { confirmAction as confirmModal } from '@/shared/confirm'
import { createBusinessRuleVersionApi, listBusinessRulesApi, patchBusinessRuleMetaApi } from '@/api/admin'
import { isApiError } from '@/shared/api'
import { ALL_RULE_CODES, FAULT_TYPE_LABELS, ROAD_LEVEL_LABELS } from '@/shared/enums'
import { formatDateTime } from '@/shared/format'
import type { BusinessRuleOut, RuleCode } from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'

type Value = Record<string, unknown>
const statutoryRepairHours = 48
const fixedRepairHoursMessage = `维修截止时间固定为 ${statutoryRepairHours} 小时。`
const information: Record<RuleCode, { title: string; subtitle: string; impact: string }> = {
  grading_rules: { title: '故障优先级', subtitle: '决定工单如何分级', impact: '报障和确认工单时用于自动分级；管理员手动调整优先级不会重新匹配此规则，已有工单也不会自动重新分级。' },
  sla_policy: { title: '响应与维修时限', subtitle: '决定工单的截止时间', impact: '工单确认时计算截止时间；派工接单时也会参考响应时限。已记录的维修截止时间不会自动重算。' },
  dispatch_scoring_weights: { title: '维修人员推荐', subtitle: '决定候选人的推荐顺序', impact: '查询候选人时按权重排序；区域授权、人员资格和在途上限仍需单独满足。' },
  rework_policy: { title: '返修与人工复核', subtitle: '决定何时转入人工复核', impact: '验收驳回时读取当前规则；返修轮次超过上限后转入人工复核。' },
  ai_candidate_ttl_hours: { title: '待确认候选单', subtitle: '决定候选单何时过期', impact: '后台定期检查，超过时限且仍未确认的候选单会被撤销。' },
}
const defaults: Record<RuleCode, Value> = {
  grading_rules: { display_names: { P1: '特急', P2: '加急', P3: '普通', P4: '观察' }, rules: [
    { rule_id: 'R1_SAFETY_OR_EXPRESS_CRITICAL', priority: 'P1', any: [{ fault_type: 'ELECTRIC_HAZARD' }, { safety_flag: true }, { road_level: 'EXPRESS', asset_importance_in: ['CRITICAL', 'HIGH'] }] },
    { rule_id: 'R2_EXPRESS_OR_MAIN_CORE_OR_CRITICAL_ASSET', priority: 'P2', any: [{ road_level: 'EXPRESS' }, { road_level: 'MAIN', fault_type_in: ['FIXTURE_DAMAGED', 'LAMP_OUT'] }, { asset_importance_in: ['CRITICAL', 'HIGH'] }] },
    { rule_id: 'R3_BRANCH_OR_MAIN_MINOR', priority: 'P3', any: [{ road_level: 'BRANCH', fault_type_in: ['LAMP_OUT', 'OCCLUDED', 'FLICKERING', 'FIXTURE_DAMAGED'] }, { road_level: 'MAIN', fault_type_in: ['OCCLUDED', 'FLICKERING', 'OTHER'] }] },
  ], default_priority: 'P4', default_rule_id: 'R4_FALLBACK_OBSERVATION' },
  sla_policy: { statutory_deadline_hours: statutoryRepairHours, response_minutes: null, emergency_notice_hours: 24, applies_to_priorities: ['P1', 'P2', 'P3', 'P4'] },
  dispatch_scoring_weights: { weights: { workload: 0.4, skill: 0.35, on_time_rate: 0.25 }, max_recommendations: 10, overload_penalty_factor: 0 },
  rework_policy: { max_rework_rounds: 2, on_exceed_action: 'FORCE_ADMIN_REVIEW' },
  ai_candidate_ttl_hours: { ttl_hours: 72 },
}
const priority: Record<string, string> = { P1: '特急', P2: '加急', P3: '普通', P4: '观察' }
const labels: Record<string, string> = { ...FAULT_TYPE_LABELS, ...ROAD_LEVEL_LABELS, CRITICAL: '关键设施', HIGH: '重要设施', NORMAL: '普通设施' }
const banner = useErrorBannerStore()
const rules = ref<BusinessRuleOut[]>([])
const selected = ref<RuleCode>('grading_rules')
const loading = ref(false)
const loadError = ref(false)
const saving = ref(false)
const historyOpen = ref(false)
const dialog = ref(false)
const mode = ref<'version' | 'meta'>('version')
const base = ref<BusinessRuleOut | null>(null)
const draft = ref<Value>({})
const description = ref('')
const active = ref(false)
const error = ref('')
const rawEditing = ref(false)
const rawText = ref('')
let loadSequence = 0
const versions = computed(() => rules.value.filter((r) => r.rule_code === selected.value).sort((a, b) => b.version - a.version))
const current = computed(() => versions.value.find((r) => r.is_active) ?? null)
const effective = computed(() => current.value?.rule_value ?? defaults[selected.value])
const obj = (v: unknown): Value => typeof v === 'object' && v !== null && !Array.isArray(v) ? v as Value : {}
const list = (v: unknown): unknown[] => Array.isArray(v) ? v : []
const clone = (v: Value): Value => JSON.parse(JSON.stringify(v)) as Value
const text = (v: unknown): string => v === null || v === undefined ? '未设置' : String(v)
const numberValue = (v: unknown): string | number => typeof v === 'number' ? v : ''
const percentage = (v: unknown): string => typeof v === 'number' ? `${Math.round(v * 10000) / 100}%` : '未设置'
const percentInput = (v: unknown): string | number => typeof v === 'number' ? Math.round(v * 10000) / 100 : ''
function conditionText(v: unknown): string {
  const names: Record<string, string> = { fault_type: '故障类型', fault_type_in: '故障类型属于', road_level: '道路等级', road_level_in: '道路等级属于', asset_importance_in: '设施重要度属于', safety_flag: '安全隐患' }
  const display = (x: unknown): string => typeof x === 'boolean' ? (x ? '有' : '无') : labels[String(x)] ?? String(x)
  return Object.entries(obj(v)).filter(([, value]) => value !== null).map(([key, value]) => `${names[key] ?? key}：${Array.isArray(value) ? value.map(display).join('、') : display(value)}`).join(' 且 ') || '未设置条件'
}
function setField(key: string, value: unknown): void { draft.value = { ...draft.value, [key]: value } }
function setNumber(key: string, value: string, nullable = false): void { setField(key, value === '' ? (nullable ? null : '') : Number(value)) }
function setWeight(key: string, value: string): void { setField('weights', { ...obj(draft.value.weights), [key]: value === '' ? '' : Number(value) / 100 }) }
function editBranch(index: number, key: string, value: unknown): void { const branches = [...list(draft.value.rules)]; branches[index] = { ...obj(branches[index]), [key]: value }; setField('rules', branches) }
function editCondition(bi: number, ci: number, key: string, value: unknown): void {
  const conditions = [...list(obj(list(draft.value.rules)[bi]).any)]
  const condition = { ...obj(conditions[ci]) }
  if (value === '') delete condition[key]; else condition[key] = value
  conditions[ci] = condition
  editBranch(bi, 'any', conditions)
}
function toggleCondition(bi: number, ci: number, key: string, value: string, checked: boolean): void {
  const condition = obj(list(obj(list(draft.value.rules)[bi]).any)[ci])
  const values = list(condition[key]).filter((v): v is string => typeof v === 'string')
  const next = checked ? [...values, value] : values.filter((v) => v !== value)
  editCondition(bi, ci, key, next.length ? next : '')
}
function moveBranch(index: number, delta: number): void { const items = [...list(draft.value.rules)]; const target = index + delta; if (target < 0 || target >= items.length) return; [items[index], items[target]] = [items[target], items[index]]; setField('rules', items) }
async function load(): Promise<void> {
  const seq = ++loadSequence
  loading.value = true; loadError.value = false
  try {
    const all: BusinessRuleOut[] = []
    for (let page = 1; ; page++) {
      const result = await listBusinessRulesApi({ page, page_size: 100 })
      if (seq !== loadSequence) return
      if (Array.isArray(result)) { all.push(...result); break }
      all.push(...result.items)
      if (all.length >= result.total) break
      if (!result.items.length) throw new Error('规则列表不完整')
    }
    rules.value = all
  } catch { if (seq === loadSequence) loadError.value = true } finally { if (seq === loadSequence) loading.value = false }
}
function hasLegacyRepairHours(rule: BusinessRuleOut | null): boolean {
  return rule?.rule_code === 'sla_policy' && rule.rule_value.statutory_deadline_hours !== statutoryRepairHours
}
function openVersion(rule: BusinessRuleOut | null = current.value): void {
  base.value = rule
  mode.value = 'version'
  const value = clone(rule?.rule_value ?? defaults[selected.value])
  if (selected.value === 'sla_policy') value.statutory_deadline_hours = statutoryRepairHours
  draft.value = value
  description.value = rule?.description ?? ''
  rawEditing.value = false
  error.value = ''
  dialog.value = true
}
function openMeta(rule: BusinessRuleOut): void { base.value = rule; mode.value = 'meta'; description.value = rule.description ?? ''; active.value = rule.is_active; error.value = ''; dialog.value = true }
function applyRaw(): boolean {
  let value: Value
  try {
    const parsed: unknown = JSON.parse(rawText.value)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error()
    value = parsed as Value
  } catch {
    error.value = '内容格式有误，请输入完整的 JSON 对象。'
    return false
  }
  if (selected.value === 'sla_policy' && value.statutory_deadline_hours !== statutoryRepairHours) {
    error.value = fixedRepairHoursMessage
    return false
  }
  draft.value = value
  rawEditing.value = false
  error.value = ''
  return true
}
function confirmAction(message: string, title: string): Promise<boolean> { return confirmModal({ title, content: message, okText: '确认', cancelText: '取消' }) }
function handleModalError(error: unknown): void { console.error('打开规则弹窗失败', error); Message.error('弹窗打开失败，请重试') }
async function toggleVersion(rule: BusinessRuleOut): Promise<void> {
  if (saving.value || loading.value || (!rule.is_active && hasLegacyRepairHours(rule))) return
  const message = rule.is_active ? `停用版本 ${rule.version} 后，系统将使用默认规则，功能不会关闭。` : `启用版本 ${rule.version} 后，同类当前启用版本将被停用。`
  saving.value = true
  try { if (!await confirmAction(message, rule.is_active ? '停用当前版本' : '启用历史版本')) return; await patchBusinessRuleMetaApi(rule.id, { is_active: !rule.is_active }); Message.success(rule.is_active ? '已停用，系统将使用默认规则' : `版本 ${rule.version} 已启用`); await load() } catch (err: unknown) { if (isApiError(err)) banner.showFromApiError(err); else { console.error('切换规则版本失败', err); Message.error('切换规则版本失败，请重试') } } finally { saving.value = false }
}
function validateDraft(): string {
  const value = draft.value
  const positiveInt = (v: unknown) => typeof v === 'number' && Number.isSafeInteger(v) && v > 0
  const id = (v: unknown) => typeof v === 'string' && v.trim().length > 0 && v.length <= 64
  if (selected.value === 'grading_rules') {
    if (!list(value.rules).length) return '请至少保留一条分级规则。'
    const ids = new Set<string>()
    for (const [bi, item] of list(value.rules).entries()) {
      const branch = obj(item)
      if (!id(branch.rule_id)) return `第 ${bi + 1} 条规则：规则标识须为 1 至 64 个字符，不能只填空格。`
      const normalized = String(branch.rule_id).trim()
      if (ids.has(normalized)) return `第 ${bi + 1} 条规则：规则标识重复，请使用不同标识。`
      ids.add(normalized)
      if (!Object.hasOwn(priority, String(branch.priority))) return `第 ${bi + 1} 条规则：请选择有效优先级。`
      if (!list(branch.any).length) return `第 ${bi + 1} 条规则：请至少添加一种匹配情形。`
      for (const [ci, condition] of list(branch.any).entries()) {
        if (!Object.values(obj(condition)).some((v) => v !== null && v !== undefined && (!Array.isArray(v) || v.length > 0))) return `第 ${bi + 1} 条规则，情形 ${ci + 1}：请至少设置一个条件。`
      }
    }
    if (!id(value.default_rule_id)) return '未命中时的规则标识须为 1 至 64 个字符，不能只填空格。'
    if (ids.has(String(value.default_rule_id).trim())) return '未命中时的规则标识不能与分级规则重复。'
    if (value.default_priority !== 'P4') return '未命中时的优先级必须为 P4 观察。'
  }
  if (selected.value === 'sla_policy') {
    if (value.statutory_deadline_hours !== statutoryRepairHours) return fixedRepairHoursMessage
    if (value.response_minutes != null && !positiveInt(value.response_minutes)) return '响应截止时间须为正整数分钟，或留空表示不单独设置。'
  }
  if (selected.value === 'dispatch_scoring_weights') {
    const w = obj(value.weights)
    const values = [w.workload, w.skill, w.on_time_rate]
    if (values.some((v) => typeof v !== 'number' || !Number.isFinite(v) || v < 0 || v > 1) || Math.abs(values.reduce<number>((sum, v) => sum + Number(v), 0) - 1) > 0.000001) return '三个推荐权重须在 0% 至 100% 之间，合计为 100%。'
    if (value.max_recommendations !== undefined && (!positiveInt(value.max_recommendations) || Number(value.max_recommendations) > 50)) return '最多推荐人数须为 1 至 50 的整数。'
  }
  if (selected.value === 'rework_policy' && !positiveInt(value.max_rework_rounds)) return '最多正常返修轮次须为正整数。'
  if (selected.value === 'ai_candidate_ttl_hours' && !positiveInt(value.ttl_hours)) return '候选单未确认时限须为正整数小时。'
  return ''
}
function serverError(err: unknown): string {
  if (!isApiError(err)) return '保存失败，请检查网络后重试。'
  const issues = err.error.details?.errors
  if (!Array.isArray(issues)) return err.error.message || '保存失败，请检查填写内容。'
  const names: Record<string, string> = { rules: '分级规则', any: '匹配情形', rule_id: '规则标识', default_rule_id: '未命中时的规则标识', priority: '优先级', weights: '推荐权重', workload: '工作负载', skill: '技能匹配', on_time_rate: '按时完成率', statutory_deadline_hours: '维修截止时间', response_minutes: '响应截止时间', max_rework_rounds: '返修轮次', ttl_hours: '候选单时限' }
  return issues.map((issue) => {
    const value = obj(issue)
    const path = list(value.loc).map((part) => /^\d+$/.test(String(part)) ? `第 ${Number(part) + 1} 项` : names[String(part)] ?? String(part)).join(' / ')
    return `${path || '规则内容'}：${text(value.msg)}`
  }).join('\n') || err.error.message || '规则校验失败。'
}
async function save(): Promise<void> {
  if (saving.value || loading.value) return
  error.value = ''
  if (mode.value === 'version' && rawEditing.value && !applyRaw()) return
  if (mode.value === 'version') {
    error.value = validateDraft()
    if (error.value) return
  }
  saving.value = true
  try {
    const savedDescription = description.value.trim() || null
    if (mode.value === 'version') {
      const payload = { rule_code: selected.value, rule_value: clone(draft.value), description: savedDescription }
      if (!await confirmAction('发布后新版本立即生效，同类当前启用版本将被停用。请确认内容与影响。', '确认发布新版本')) return
      await createBusinessRuleVersionApi(payload)
      Message.success('新版本已发布并启用')
    } else if (base.value) {
      const rule = base.value
      const nextActive = active.value
      const changed = nextActive !== rule.is_active
      if (changed && nextActive && hasLegacyRepairHours(rule)) {
        error.value = fixedRepairHoursMessage
        return
      }
      if (changed && !await confirmAction(nextActive ? '启用此版本会停用同类当前启用版本。' : '停用后系统将使用默认规则。', '确认更改启用状态')) return
      await patchBusinessRuleMetaApi(rule.id, { description: savedDescription, ...(changed ? { is_active: nextActive } : {}) })
      Message.success('版本信息已保存')
    }
    dialog.value = false; await load()
  } catch (err: unknown) { error.value = serverError(err) } finally { saving.value = false }
}
onMounted(() => { banner.clear(); void load() })
</script>

<template>
  <main class="rules-page">
    <header class="page-head"><div><h1>业务规则</h1><p>查看系统如何处理工单，并通过版本管理调整规则。</p></div><a-button :loading="loading" :disabled="loading || saving" @click="load">{{ loading ? '正在刷新…' : '刷新规则' }}</a-button></header>
    <div v-if="loadError" class="notice" role="alert">规则加载不完整，当前状态无法确认。请重新加载后再操作。 <a-button @click="load">重新加载</a-button></div>
    <div v-else-if="loading && !rules.length" class="notice">正在读取规则和版本…</div>
    <div v-else class="workspace">
      <nav class="rule-nav" aria-label="规则类别"><div class="nav-heading">规则类别 <span>{{ ALL_RULE_CODES.length }}</span></div><button v-for="code in ALL_RULE_CODES" :key="code" type="button" class="nav-item" :class="{ selected: selected === code }" :aria-current="selected === code ? 'page' : undefined" @click="selected = code; historyOpen = false"><span class="nav-title">{{ information[code].title }}</span><span class="nav-sub">{{ information[code].subtitle }}</span></button></nav>
      <section class="rule-content" :data-testid="`rule-row-${selected}`">
        <div class="rule-heading"><div><div class="status-line"><span class="dot" :class="{ fallback: !current }"></span>{{ current ? `当前启用 · 版本 ${current.version}` : '当前使用系统默认规则' }}</div><h2>{{ information[selected].title }}</h2><p>{{ information[selected].impact }}</p></div><a-button type="primary" :disabled="loading || saving" @click="openVersion()">调整并发布新版本</a-button></div>
        <div v-if="!current" class="fallback-note">没有启用的自定义版本。系统会使用内置默认值，功能仍会继续运行。</div><div v-else class="version-note">版本 {{ current.version }} 创建于 {{ formatDateTime(current.created_at) }}<span v-if="current.description">　{{ current.description }}</span></div>
        <section class="effective">
          <h3>当前规则</h3><p class="section-sub">以下内容{{ current ? '来自当前启用版本' : '为系统内置默认值' }}。</p>
          <template v-if="selected === 'grading_rules'"><p class="explain">从上到下依次判断，命中第一条即确定优先级。同一条内满足任一情形即可；每个情形中列出的条件须同时满足。</p><ol class="grading-list"><li v-for="(branch, index) in list(effective.rules)" :key="index"><span class="grade-number">{{ index + 1 }}</span><div><strong>{{ text(obj(branch).priority) }} {{ priority[String(obj(branch).priority)] || '' }}</strong><small>规则标识：{{ text(obj(branch).rule_id) }}</small><ul><li v-for="(condition, ci) in list(obj(branch).any)" :key="ci">{{ conditionText(condition) }}</li></ul></div></li></ol><div class="fallback-grade">以上均未命中时：{{ text(effective.default_priority) }} {{ priority[String(effective.default_priority)] || '' }} <small>规则标识：{{ text(effective.default_rule_id) }}</small></div><p class="fine">电气安全隐患或安全标志仍会单独触发安全处置标志。等级显示名称仅保存为配置，不会自动修改页面文案。</p></template>
          <div v-else-if="selected === 'sla_policy'" class="facts">
            <div>
              <span>{{ hasLegacyRepairHours(current) ? '旧版保存的维修截止时间' : '维修截止时间' }}</span>
              <strong>{{ effective.statutory_deadline_hours == null ? '未设置' : `${text(effective.statutory_deadline_hours)} 小时` }}</strong>
              <p v-if="hasLegacyRepairHours(current)">{{ fixedRepairHoursMessage }}请发布新版本替代此旧规则。</p>
              <p v-else>从确认工单开始计算，适用于全部优先级。</p>
            </div>
            <div><span>响应截止时间</span><strong>{{ effective.response_minutes == null ? '不单独设置' : `${text(effective.response_minutes)} 分钟` }}</strong><p>设置时从工单确认开始计算，派工接单期限也参考此值。</p></div>
            <div><span>紧急告知时间</span><strong>{{ text(effective.emergency_notice_hours ?? 24) }} 小时</strong><p>当前运行逻辑未读取此字段。</p></div>
          </div>
          <div v-else-if="selected === 'dispatch_scoring_weights'" class="facts"><div><span>工作负载</span><strong>{{ percentage(obj(effective.weights).workload) }}</strong><p>在途任务越少，负载得分越高。</p></div><div><span>技能匹配</span><strong>{{ percentage(obj(effective.weights).skill) }}</strong><p>维修人员技能是否匹配故障类型。</p></div><div><span>按时完成率</span><strong>{{ percentage(obj(effective.weights).on_time_rate) }}</strong><p>无历史记录时按 50% 计算。</p></div><div><span>最多推荐人数</span><strong>{{ text(effective.max_recommendations ?? 10) }} 人</strong><p>仅限制推荐列表数量。</p></div><div><span>超载惩罚系数</span><strong>{{ text(effective.overload_penalty_factor ?? 0) }}</strong><p>当前推荐计算未读取此字段；超出在途上限的人员会被排除。</p></div></div>
          <div v-else-if="selected === 'rework_policy'" class="statement"><strong>最多正常返修 {{ text(effective.max_rework_rounds) }} 轮</strong><p>验收驳回时，若返修轮次超过此值，工单进入人工复核。</p></div><div v-else class="statement"><strong>超过 {{ text(effective.ttl_hours) }} 小时未确认</strong><p>后台下次扫描时将撤销仍待确认的候选单，并通知报障人。</p></div>
          <details class="raw"><summary>查看完整规则数据</summary><pre>{{ JSON.stringify(effective, null, 2) }}</pre></details>
        </section>
        <section class="versions">
          <div class="section-header"><div><h3>版本记录</h3><p class="section-sub">发布会生成新版本。原有版本可查看，符合现行要求的版本可重新启用。</p></div><a-button type="text" :aria-expanded="historyOpen" @click="historyOpen = !historyOpen">{{ historyOpen ? '收起版本' : `查看版本（${versions.length}）` }}</a-button></div>
          <p v-if="!versions.length" class="fine">暂无已保存版本。系统当前使用内置默认值。</p>
          <div v-else-if="historyOpen">
            <article v-for="version in versions" :key="version.id" class="history-row" :data-testid="`rule-version-${version.id}`">
              <div>
                <strong>版本 {{ version.version }}</strong><span class="pill" :class="{ 'is-inactive': !version.is_active }">{{ version.is_active ? '启用中' : '已停用' }}</span>
                <p>{{ formatDateTime(version.created_at) }}<template v-if="version.description"> · {{ version.description }}</template></p>
                <p v-if="hasLegacyRepairHours(version)">旧版维修截止时间记录为 {{ version.rule_value.statutory_deadline_hours == null ? '未设置' : `${text(version.rule_value.statutory_deadline_hours)} 小时` }}。可基于此版本发布符合 {{ statutoryRepairHours }} 小时要求的新规则。</p>
              </div>
              <div class="history-actions">
                <a-button type="text" :disabled="saving || loading" @click="openVersion(version)">基于此版本调整</a-button>
                <a-button type="text" :disabled="saving || loading" @click="openMeta(version)">编辑说明</a-button>
                <a-button type="text" :disabled="saving || loading || (!version.is_active && hasLegacyRepairHours(version))" @click="toggleVersion(version)">{{ version.is_active ? '停用' : '启用' }}</a-button>
              </div>
              <details><summary>查看此版本内容</summary><pre>{{ JSON.stringify(version.rule_value, null, 2) }}</pre></details>
            </article>
          </div>
        </section>
      </section>
    </div>
    <AccessibleModal v-model:visible="dialog" :title="mode === 'version' ? `调整${information[selected].title}` : `编辑版本 ${base?.version}`" width="min(760px, 94vw)" :mask-closable="!saving" :esc-to-close="!saving" :closable="!saving" :render-to-body="false" @error="handleModalError">
      <template #default="{ popupContainer }">
        <fieldset class="editor" :disabled="saving">
          <p v-if="mode === 'version'" class="explain">基于{{ base ? `版本 ${base.version}` : '系统默认值' }}创建新版本。发布后立即生效，并停用同类当前版本。</p><p v-else class="explain">只能更改版本说明和启用状态；规则内容不能原地修改。</p><div v-if="error" role="alert" class="dialog-error">{{ error }}</div>
          <template v-if="mode === 'version' && !rawEditing">
            <template v-if="selected === 'grading_rules'">
              <p class="explain">按顺序判断，每条规则只需满足其中一个情形；一个情形中的条件需要同时满足。</p><article v-for="(branch, bi) in list(draft.rules)" :key="bi" class="branch">
                <div class="branch-head"><strong>第 {{ bi + 1 }} 条</strong><div><a-button type="text" :disabled="bi === 0" @click="moveBranch(bi, -1)">上移</a-button><a-button type="text" :disabled="bi === list(draft.rules).length - 1" @click="moveBranch(bi, 1)">下移</a-button><a-button type="text" @click="setField('rules', list(draft.rules).filter((_, i) => i !== bi))">删除</a-button></div></div><div class="fields"><label>规则标识<a-input :model-value="String(obj(branch).rule_id ?? '')" :input-attrs="{ maxlength: 64 }" :disabled="saving" @input="(value: string) => editBranch(bi, 'rule_id', value)" /></label><label>命中后的优先级<a-select :model-value="String(obj(branch).priority ?? '')" :popup-container="popupContainer" :disabled="saving" @change="(value) => editBranch(bi, 'priority', value)"><a-option v-for="(label, code) in priority" :key="code" :value="code">{{ code }} {{ label }}</a-option></a-select></label></div>
                <div v-for="(condition, ci) in list(obj(branch).any)" :key="ci" class="condition"><div class="branch-head"><strong>情形 {{ ci + 1 }}</strong><a-button type="text" @click="editBranch(bi, 'any', list(obj(branch).any).filter((_, i) => i !== ci))">删除情形</a-button></div><div class="fields"><label>故障类型<a-select :model-value="String(obj(condition).fault_type ?? '')" :popup-container="popupContainer" :disabled="saving" @change="(value) => editCondition(bi, ci, 'fault_type', value)"><a-option value="">不限</a-option><a-option v-for="(label, code) in FAULT_TYPE_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label><label>道路等级<a-select :model-value="String(obj(condition).road_level ?? '')" :popup-container="popupContainer" :disabled="saving" @change="(value) => editCondition(bi, ci, 'road_level', value)"><a-option value="">不限</a-option><a-option v-for="(label, code) in ROAD_LEVEL_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label><label>安全隐患<a-select :model-value="obj(condition).safety_flag === true ? 'true' : obj(condition).safety_flag === false ? 'false' : ''" :popup-container="popupContainer" :disabled="saving" @change="(value) => editCondition(bi, ci, 'safety_flag', value === '' ? '' : value === 'true')"><a-option value="">不限</a-option><a-option value="true">有</a-option><a-option value="false">无</a-option></a-select></label></div><fieldset v-for="group in [{ key: 'fault_type_in', title: '故障类型属于', options: FAULT_TYPE_LABELS }, { key: 'road_level_in', title: '道路等级属于', options: ROAD_LEVEL_LABELS }, { key: 'asset_importance_in', title: '设施重要度属于', options: { CRITICAL: '关键', HIGH: '重要', NORMAL: '普通' } }]" :key="group.key" class="check-group"><legend>{{ group.title }}（不选表示不限）</legend><a-checkbox v-for="(label, code) in group.options" :key="code" :model-value="list(obj(condition)[group.key]).includes(code)" :disabled="saving" @change="(checked) => toggleCondition(bi, ci, group.key, String(code), checked === true)">{{ label }}</a-checkbox></fieldset></div><a-button type="text" @click="editBranch(bi, 'any', [...list(obj(branch).any), {}])">＋ 添加一种情形</a-button>
              </article><a-button @click="setField('rules', [...list(draft.rules), { rule_id: '', priority: 'P3', any: [{}] }])">添加分级规则</a-button><div class="fields"><label>未命中时的优先级<a-input model-value="P4 观察" disabled /></label><label>未命中时的规则标识<a-input :model-value="String(draft.default_rule_id ?? '')" :disabled="saving" @input="(value: string) => setField('default_rule_id', value)" /></label></div><p class="fine">规则标识用于记录命中结果，必须各不相同。其他字段会随原内容保留。</p>
            </template>
            <div v-else-if="selected === 'sla_policy'" class="fields">
              <div class="fixed-field">
                <span>维修截止时间</span>
                <strong data-testid="sla-repair-hours">{{ statutoryRepairHours }} 小时</strong>
                <small>法定时限，从确认工单起算，适用于全部优先级。</small>
                <small v-if="hasLegacyRepairHours(base)">此时限用于新版本，旧版仍保留原值。</small>
              </div>
              <label>响应截止时间（分钟）<a-input :model-value="String(numberValue(draft.response_minutes))" :input-attrs="{ type: 'number', min: 1, step: 1, 'data-testid': 'sla-response-minutes' }" placeholder="留空表示不单独设置" :disabled="saving" @input="(value: string) => setNumber('response_minutes', value, true)" /><small>留空为不单独设置，不要填写 0。</small></label>
              <p class="fine">紧急告知时间等其他字段会原样保留。当前运行逻辑未读取紧急告知时间。</p>
            </div>
            <div v-else-if="selected === 'dispatch_scoring_weights'" class="fields"><label v-for="item in [{ key: 'workload', label: '工作负载权重' }, { key: 'skill', label: '技能匹配权重' }, { key: 'on_time_rate', label: '按时完成率权重' }]" :key="item.key">{{ item.label }}（%）<a-input :model-value="String(percentInput(obj(draft.weights)[item.key]))" :input-attrs="{ type: 'number', min: 0, max: 100, step: 0.01 }" :disabled="saving" @input="(value: string) => setWeight(item.key, value)" /></label><label>最多推荐人数<a-input :model-value="String(numberValue(draft.max_recommendations ?? 10))" :input-attrs="{ type: 'number', min: 1, max: 50, step: 1 }" :disabled="saving" @input="(value: string) => setNumber('max_recommendations', value)" /><small>1 至 50 人；三个权重合计须为 100%。</small></label><p class="fine">超载惩罚系数会原样保留，当前推荐计算未读取该字段。</p></div>
            <div v-else-if="selected === 'rework_policy'" class="fields"><label>最多正常返修轮次<a-input :model-value="String(numberValue(draft.max_rework_rounds))" :input-attrs="{ type: 'number', min: 1, step: 1 }" :disabled="saving" @input="(value: string) => setNumber('max_rework_rounds', value)" /><small>超过此轮次后进入人工复核。</small></label></div><div v-else class="fields"><label>候选单未确认时限（小时）<a-input :model-value="String(numberValue(draft.ttl_hours))" :input-attrs="{ type: 'number', min: 1, step: 1 }" :disabled="saving" @input="(value: string) => setNumber('ttl_hours', value)" /><small>超过时限后由后台扫描撤销。</small></label></div>
          </template>
          <details v-if="mode === 'version'" class="raw">
            <summary>查看或编辑完整规则数据</summary>
            <p class="fine">表单未展示的字段会保留。直接编辑数据适合熟悉规则结构的管理员。<template v-if="selected === 'sla_policy'">{{ fixedRepairHoursMessage }}</template></p>
            <a-button v-if="!rawEditing" @click="rawText = JSON.stringify(draft, null, 2); rawEditing = true">编辑完整数据</a-button>
            <template v-else>
              <a-textarea v-model="rawText" class="json-input" :disabled="saving" :textarea-attrs="{ 'aria-label': '完整规则数据' }" />
              <a-button @click="applyRaw">应用数据到表单</a-button>
              <a-button v-if="selected === 'sla_policy'" type="text" @click="rawEditing = false; error = ''">放弃完整数据编辑</a-button>
            </template>
            <pre v-if="!rawEditing">{{ JSON.stringify(draft, null, 2) }}</pre>
          </details>
          <template v-if="mode === 'meta'">
            <a-checkbox v-model="active" :disabled="saving || (!base?.is_active && hasLegacyRepairHours(base))">启用此版本</a-checkbox>
            <p v-if="hasLegacyRepairHours(base)" class="fine">{{ fixedRepairHoursMessage }}停用后，此旧版本不能再启用。</p>
          </template>
          <label class="description">{{ mode === 'version' ? '变更说明' : '版本说明' }}<a-input v-model="description" :input-attrs="{ maxlength: 512 }" :disabled="saving" placeholder="例如：调整维修人员推荐权重" /></label>
        </fieldset>
      </template><template #footer><a-button :disabled="saving" @click="dialog = false">取消</a-button> <a-button type="primary" :loading="saving" :disabled="saving" @click="save">{{ saving ? '正在保存…' : mode === 'version' ? '发布新版本' : '保存说明和状态' }}</a-button></template>
    </AccessibleModal>
  </main>
</template>

<style scoped>
.rules-page { color: var(--tomori-text); }
.page-head { display: flex; justify-content: space-between; align-items: center; gap: 20px; margin: 4px 0 24px; }
.page-head h1 { font-size: 24px; font-weight: 600; margin: 0 0 6px; }
.page-head p, .rule-heading p, .section-sub { color: var(--tomori-text-secondary); margin: 0; line-height: 1.6; font-size: 14px; }
.workspace { display: grid; grid-template-columns: 240px minmax(0, 1fr); align-items: start; gap: 20px; }
.rule-nav { background: var(--tomori-surface); border: 1px solid var(--tomori-border); border-radius: 6px; padding: 12px 8px; }
.nav-heading { padding: 5px 12px 12px; font-size: 13px; font-weight: 500; color: var(--tomori-text-muted); display: flex; justify-content: space-between; }
.nav-item { width: 100%; display: block; text-align: left; color: var(--tomori-text); background: transparent; border: 0; border-left: 3px solid transparent; border-radius: 4px; padding: 12px; font: inherit; cursor: pointer; }
.nav-item.selected { background: #e8f3ff; border-left-color: #165dff; color: #0e42d2; }
.nav-item:hover { background: #f2f7ff; }
.nav-title, .nav-sub { display: block; }
.nav-title { font-size: 14px; font-weight: 500; }
.nav-sub { color: var(--tomori-text-secondary); font-size: 12px; margin-top: 4px; }
.rule-content { min-width: 0; background: var(--tomori-surface); border: 1px solid var(--tomori-border); border-radius: 6px; overflow: hidden; }
.rule-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 24px; padding: 28px 30px 20px; }
.rule-heading h2 { font-size: 22px; font-weight: 600; margin: 9px 0; }
.rule-heading p { max-width: 64ch; }
.status-line { font-size: 13px; font-weight: 500; color: var(--tomori-success); display: flex; align-items: center; gap: 7px; }
.dot { width: 8px; height: 8px; background: #008026; border-radius: 50%; }
.dot.fallback { background: #a64500; }
.primary { border: 1px solid var(--tomori-primary); border-radius: 4px; background: var(--tomori-primary); color: #fff; min-height: 40px; padding: 8px 16px; font: inherit; font-size: 14px; font-weight: 500; cursor: pointer; white-space: nowrap; }
.primary:hover:not(:disabled) { background: #0e42d2; border-color: #0e42d2; }
.primary:disabled { opacity: .5; cursor: not-allowed; }
.version-note, .fallback-note { margin: 0 30px; padding: 12px 14px; background: var(--tomori-surface-muted); color: var(--tomori-text-secondary); font-size: 13px; line-height: 1.6; border-radius: 4px; }
.fallback-note, .notice { background: #fff7e8; color: #83540f; }
.notice { padding: 20px; border-radius: 4px; }
.effective, .versions { padding: 26px 30px; }
.versions { border-top: 1px solid var(--tomori-border); }
.effective h3, .versions h3 { margin: 0 0 5px; font-size: 16px; font-weight: 600; }
.section-sub { margin-bottom: 20px; }
.explain, .fine { font-size: 13px; line-height: 1.7; color: var(--tomori-text-secondary); }
.facts { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1px; background: var(--tomori-border); border: 1px solid var(--tomori-border); border-radius: 6px; overflow: hidden; }
.facts > div { background: var(--tomori-surface-muted); padding: 18px; min-width: 0; }
.facts span { display: block; font-size: 13px; color: var(--tomori-text-secondary); }
.facts strong { display: block; font-size: 20px; font-weight: 600; margin-top: 8px; font-variant-numeric: tabular-nums; }
.facts p, .statement p { color: var(--tomori-text-secondary); font-size: 12px; line-height: 1.6; margin: 8px 0 0; }
.statement { background: #e8f3ff; border-left: 3px solid #165dff; padding: 20px; }
.statement strong { font-size: 20px; }
.grading-list { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--tomori-border); }
.grading-list > li { display: flex; gap: 15px; border-bottom: 1px solid var(--tomori-border); padding: 16px 0; }
.grade-number { flex: none; width: 28px; height: 28px; display: grid; place-items: center; background: #e8f3ff; color: #0e42d2; border-radius: 50%; font-weight: 600; }
.grading-list small, .fallback-grade small { color: var(--tomori-text-muted); font-size: 12px; margin-left: 8px; overflow-wrap: anywhere; }
.grading-list ul { margin: 9px 0 0; padding-left: 19px; color: var(--tomori-text-secondary); font-size: 13px; line-height: 1.9; }
.fallback-grade { margin-top: 14px; padding: 12px 15px; background: var(--tomori-surface-muted); font-size: 13px; font-weight: 500; }
.raw { margin-top: 20px; color: var(--tomori-text-secondary); font-size: 13px; }
.raw summary, .history-row summary { cursor: pointer; color: #0e42d2; font-weight: 500; }
pre { overflow: auto; max-height: 300px; padding: 14px; background: var(--tomori-surface-muted); color: var(--tomori-text-secondary); border-radius: 4px; font-size: 12px; }
.section-header, .branch-head { display: flex; justify-content: space-between; align-items: start; gap: 12px; }
.text-button { background: none; border: 0; color: #0e42d2; font: inherit; font-size: 13px; font-weight: 500; padding: 5px; cursor: pointer; }
.text-button:disabled { color: #86909c; cursor: not-allowed; }
.history-row { border-top: 1px solid var(--tomori-border); padding: 15px 0; display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.history-row p { margin: 6px 0 0; font-size: 12px; color: var(--tomori-text-muted); font-variant-numeric: tabular-nums; }
.history-row details { width: 100%; font-size: 12px; }
.history-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.pill { display: inline-block; margin-left: 9px; padding: 3px 7px; border-radius: 4px; background: #e8ffea; color: var(--tomori-success); font-size: 12px; }
.pill.is-inactive { background: #f2f3f5; color: var(--tomori-text-secondary); }
.editor { max-height: 65vh; overflow-y: auto; padding: 0 4px; border: 0; min-width: 0; margin: 0; }
.dialog-error { white-space: pre-line; color: var(--tomori-danger); background: #ffece8; padding: 10px 12px; margin-bottom: 14px; }
.fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin: 15px 0; }
.fields label, .fixed-field, .description { display: flex; flex-direction: column; gap: 6px; color: var(--tomori-text); font-size: 13px; font-weight: 500; }
.fields small { font-weight: 400; color: var(--tomori-text-secondary); font-size: 12px; line-height: 1.6; }
.description { margin: 20px 0 4px; }
.check-line { display: flex; gap: 8px; align-items: center; }
.json-input { min-height: 220px; font-family: monospace; font-size: 12px; margin: 8px 0; }
.branch { border: 1px solid var(--tomori-border); border-radius: 6px; padding: 15px; margin: 12px 0; }
.condition { background: var(--tomori-surface-muted); border-radius: 4px; padding: 12px; margin: 10px 0; }
.check-group { border: 0; padding: 0; margin: 12px 0; font-size: 12px; color: var(--tomori-text-secondary); }
.check-group legend { font-weight: 500; margin-bottom: 5px; }
.check-group label { display: inline-flex; align-items: center; margin: 4px 12px 4px 0; }
@media (max-width: 900px) { .workspace { grid-template-columns: 1fr; } .rule-nav { display: flex; overflow-x: auto; gap: 4px; } .nav-heading { display: none; } .nav-item { min-width: 140px; border-left: 0; border-bottom: 3px solid transparent; } .nav-item.selected { border-bottom-color: #165dff; } .facts { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 560px) { .page-head, .rule-heading { align-items: stretch; flex-direction: column; } .page-head { gap: 12px; } .page-head button, .rule-heading .primary { align-self: flex-start; } .rule-heading, .effective, .versions { padding: 20px; } .version-note, .fallback-note { margin: 0 20px; } .facts, .fields { grid-template-columns: 1fr; } .section-header { flex-direction: column; } .grading-list small { display: block; margin: 4px 0 0; } .editor { max-height: 60vh; } .primary, .text-button { min-height: 44px; } }
</style>
