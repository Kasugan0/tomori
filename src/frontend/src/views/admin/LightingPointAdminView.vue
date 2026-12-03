<script setup lang="ts">
import '@/styles/admin.css'
import { onMounted, ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import {
  createLightingPointApi,
  listLightingPointsApi,
  updateLightingPointApi,
} from '@/api/admin'
import { isApiError } from '@/shared/api'
import {
  POINT_STATUS_LABELS,
  POWER_SUPPLY_LABELS,
  ROAD_LEVEL_LABELS,
} from '@/shared/enums'
import type {
  LightingPointOut,
  LightingPointStatus,
  PowerSupplyType,
  RoadLevel,
} from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'

const bannerStore = useErrorBannerStore()
const metadataStore = useMetadataStore()

const points = ref<LightingPointOut[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const saving = ref(false)
const dialogVisible = ref(false)
const editing = ref<LightingPointOut | null>(null)
const dialogError = ref('')

const filters = ref<{
  region_id: number | undefined
  status: LightingPointStatus | undefined
  keyword: string
}>({
  region_id: undefined,
  status: undefined,
  keyword: '',
})

const form = ref({
  point_code: '',
  pole_number: '',
  region_id: undefined as number | undefined,
  name: '',
  road_name: '',
  road_level: 'BRANCH' as RoadLevel,
  longitude: 114.3,
  latitude: 30.5,
  install_height_m: '8',
  lamp_count: 1,
  power_supply_type: 'GRID' as PowerSupplyType,
  status: 'IN_SERVICE' as LightingPointStatus,
  description: '',
})

let loadSequence = 0

async function load(targetPage = page.value): Promise<void> {
  page.value = targetPage
  const sequence = ++loadSequence
  loading.value = true
  try {
    const params = {
      region_id: filters.value.region_id,
      status: filters.value.status,
      keyword: filters.value.keyword.trim() || undefined,
      page: targetPage,
      page_size: pageSize.value,
    }
    while (true) {
      const res = await listLightingPointsApi(params, true)
      if (sequence !== loadSequence) return
      const lastPage = Math.max(1, Math.ceil(res.total / params.page_size))
      if (params.page > lastPage) {
        params.page = lastPage
        page.value = lastPage
        continue
      }
      points.value = res.items
      total.value = res.total
      break
    }
  } catch (err: unknown) {
    if (sequence === loadSequence && isApiError(err) && err.httpStatus !== 401) bannerStore.showFromApiError(err)
  } finally {
    if (sequence === loadSequence) loading.value = false
  }
}

function handleSearch(): void {
  void load(1)
}

function handleReset(): void {
  filters.value = { region_id: undefined, status: undefined, keyword: '' }
  void load(1)
}

function handleModalError(error: unknown): void {
  console.error('打开照明点位弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

function numericInput(value: string): number {
  return value.trim() === '' ? NaN : Number(value)
}

function openCreate(): void {
  editing.value = null
  dialogError.value = ''
  form.value = {
    point_code: '',
    pole_number: '',
    region_id: metadataStore.regions[0]?.id,
    name: '',
    road_name: '',
    road_level: 'BRANCH',
    longitude: 114.3,
    latitude: 30.5,
    install_height_m: '8',
    lamp_count: 1,
    power_supply_type: 'GRID',
    status: 'IN_SERVICE',
    description: '',
  }
  dialogVisible.value = true
}

function openEdit(point: LightingPointOut): void {
  editing.value = point
  dialogError.value = ''
  form.value = {
    point_code: point.point_code,
    pole_number: point.pole_number ?? '',
    region_id: point.region_id,
    name: point.name,
    road_name: point.road_name,
    road_level: point.road_level,
    longitude: Number(point.longitude),
    latitude: Number(point.latitude),
    install_height_m: point.install_height_m === null ? '' : String(point.install_height_m),
    lamp_count: point.lamp_count,
    power_supply_type: point.power_supply_type,
    status: point.status,
    description: point.description ?? '',
  }
  dialogVisible.value = true
}

async function handleSave(): Promise<void> {
  if (!form.value.name.trim() || !form.value.road_name.trim()) {
    Message.warning('点位名称与道路名称必填')
    return
  }
  if (!Number.isInteger(form.value.lamp_count) || form.value.lamp_count < 1 || !Number.isFinite(form.value.longitude) || !Number.isFinite(form.value.latitude)) {
    Message.warning('请填写有效的灯头数量和经纬度')
    return
  }
  const heightTrimmed = String(form.value.install_height_m).trim()
  const parsedHeight = heightTrimmed === '' ? null : Number(heightTrimmed)
  if (parsedHeight !== null && Number.isNaN(parsedHeight)) {
    Message.warning('安装高度格式不正确')
    return
  }
  const poleNumber = form.value.pole_number.trim()
  if (Array.from(poleNumber).length > 64) {
    Message.warning('杆号不能超过 64 个字符')
    return
  }
  saving.value = true
  dialogError.value = ''
  try {
    if (editing.value) {
      await updateLightingPointApi(editing.value.id, {
        region_id: form.value.region_id,
        pole_number: poleNumber || null,
        name: form.value.name.trim(),
        road_name: form.value.road_name.trim(),
        road_level: form.value.road_level,
        longitude: form.value.longitude,
        latitude: form.value.latitude,
        install_height_m: parsedHeight,
        lamp_count: form.value.lamp_count,
        power_supply_type: form.value.power_supply_type,
        status: form.value.status,
        description: form.value.description.trim() || null,
      })
      Message.success('点位已更新')
    } else {
      if (!form.value.point_code.trim() || form.value.region_id === undefined) {
        Message.warning('点位编码与所属区域必填')
        return
      }
      await createLightingPointApi({
        point_code: form.value.point_code.trim(),
        region_id: form.value.region_id,
        pole_number: poleNumber || null,
        name: form.value.name.trim(),
        road_name: form.value.road_name.trim(),
        road_level: form.value.road_level,
        longitude: form.value.longitude,
        latitude: form.value.latitude,
        install_height_m: parsedHeight,
        lamp_count: form.value.lamp_count,
        power_supply_type: form.value.power_supply_type,
        description: form.value.description.trim() || null,
      })
      Message.success('点位已创建')
    }
    dialogVisible.value = false
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) {
      if (err.error.code === 'POINT_HAS_ACTIVE_TICKET') {
        dialogError.value = '该点位存在活跃故障工单，暂不允许变更所属区域 (422 POINT_HAS_ACTIVE_TICKET)'
        Message.error('该点位存在活跃故障工单，禁止变更所属区域')
      } else if (err.error.message) {
        dialogError.value = err.error.message
      }
      bannerStore.showFromApiError(err)
    }
  } finally {
    saving.value = false
  }
}

onMounted(async () => {
  bannerStore.clear()
  try {
    await Promise.all([metadataStore.loadRegions(), load(1)])
  } catch {
    // 全局错误横幅已处理
  }
})
</script>

<template>
  <div class="admin-page admin-page--points">
    <header class="admin-page-header">
      <div class="admin-heading">
        <h2 class="tomori-page-title">照明点位档案管理</h2>
        <p class="admin-page-description">按区域和道路查找照明点位，维护位置、灯头数量与运行状态，为故障定位提供依据。</p>
      </div>
      <a-button type="primary" @click="openCreate">新增照明点位</a-button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="point-filter-title">
      <div class="admin-section-heading">
        <h3 id="point-filter-title">筛选点位</h3>
        <p class="admin-section-hint">组合区域、状态与关键词后查询。</p>
      </div>
      <div class="filter-row">
        <label class="filter-field">
          <span class="filter-label">区域范围</span>
          <a-select :model-value="filters.region_id" placeholder="全部区域" allow-clear @change="(value) => { filters.region_id = typeof value === 'number' ? value : undefined }">
            <a-option v-for="r in metadataStore.regions" :key="r.id" :value="r.id">{{ r.name }}</a-option>
          </a-select>
        </label>
        <label class="filter-field filter-field--compact">
          <span class="filter-label">点位状态</span>
          <a-select :model-value="filters.status" placeholder="全部状态" allow-clear @change="(value) => { filters.status = value ? value as LightingPointStatus : undefined }">
            <a-option v-for="(label, code) in POINT_STATUS_LABELS" :key="code" :value="code">{{ label }}</a-option>
          </a-select>
        </label>
        <div class="filter-field filter-field--wide">
          <label class="filter-label" for="point-keyword">点位关键词</label>
          <a-input v-model="filters.keyword" :input-attrs="{ id: 'point-keyword' }" placeholder="点位编码 / 杆号 / 名称 / 道路" @press-enter="handleSearch" />
        </div>
        <div class="filter-actions">
          <a-button type="primary" :disabled="loading" @click="handleSearch">查询</a-button>
          <a-button @click="handleReset">重置</a-button>
        </div>
      </div>
    </section>

    <section class="admin-panel admin-results" aria-labelledby="point-results-title" :aria-busy="loading">
      <div class="admin-result-header">
        <div class="admin-result-heading">
          <h3 id="point-results-title">照明点位</h3>
          <p>查看点位归属、道路等级与供电属性。</p>
        </div>
        <span v-if="!loading" class="admin-result-total">共 <strong>{{ total }}</strong> 个点位</span>
      </div>
      <div class="admin-table-scroll" role="region" aria-label="照明点位列表，可横向滚动查看全部字段与操作" tabindex="0">
        <a-table :data="points" :loading="loading" :pagination="false" row-key="id" size="medium" :scroll="{ x: 1040 }">
          <template #tr="{ record }"><tr :data-testid="record ? `point-row-${record.point_code}` : undefined" /></template>
          <template #columns>
            <a-table-column title="点位编码"><template #cell="{ record }"><code>{{ record.point_code }}</code></template></a-table-column>
            <a-table-column title="杆号"><template #cell="{ record }">{{ record.pole_number ?? '—' }}</template></a-table-column>
            <a-table-column title="点位名称" data-index="name" />
            <a-table-column title="所属区域"><template #cell="{ record }">{{ record.region_name || `区域#${record.region_id}` }}</template></a-table-column>
            <a-table-column title="道路 / 等级"><template #cell="{ record }"><div class="cell-stack"><span>{{ record.road_name }}</span><span class="cell-secondary">{{ ROAD_LEVEL_LABELS[(record as LightingPointOut).road_level] }}</span></div></template></a-table-column>
            <a-table-column title="灯头数" data-index="lamp_count" />
            <a-table-column title="供电"><template #cell="{ record }">{{ POWER_SUPPLY_LABELS[(record as LightingPointOut).power_supply_type] }}</template></a-table-column>
            <a-table-column title="状态"><template #cell="{ record }"><a-tag size="small" :color="record.status === 'IN_SERVICE' ? 'green' : 'gray'">{{ POINT_STATUS_LABELS[(record as LightingPointOut).status] }}</a-tag></template></a-table-column>
            <a-table-column title="操作"><template #cell="{ record }"><a-button size="small" @click="openEdit(record as LightingPointOut)">编辑</a-button></template></a-table-column>
          </template>
          <template #empty><strong>暂无点位数据</strong><p>调整筛选条件，或通过“新增照明点位”建立档案。</p></template>
        </a-table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <a-pagination v-model:current="page" :page-size="pageSize" :total="total" show-total @change="(p: number) => load(p)" />
      </div>
    </section>

    <AccessibleModal v-model:visible="dialogVisible" :title="editing ? '编辑照明点位' : '新增照明点位'" width="640px" :render-to-body="false" :mask-closable="!saving" :esc-to-close="!saving" :closable="!saving" @error="handleModalError">
      <template #default="{ popupContainer }">
        <p class="admin-dialog-intro">道路等级用于故障分级；供电方式仅记录设施属性，不提供供电控制。</p>
        <a-alert v-if="dialogError" type="error" :closable="false" show-icon class="dialog-error" :title="dialogError" />
        <div class="dialog-grid">
          <label><div class="field-label">点位编码</div><a-input v-model="form.point_code" :disabled="Boolean(editing) || saving" placeholder="如 SL-WH-HGY-00187" /></label>
          <label><div class="field-label">杆号（可选）</div><a-input v-model="form.pole_number" :disabled="saving" placeholder="请输入杆号" /></label>
          <label><div class="field-label">所属区域</div><a-select v-model="form.region_id" :popup-container="popupContainer" :disabled="saving"><a-option v-for="r in metadataStore.regions" :key="r.id" :value="r.id">{{ r.name }}</a-option></a-select></label>
          <label><div class="field-label">点位名称</div><a-input v-model="form.name" :disabled="saving" placeholder="如 雄楚大道 K3+250 左侧第 7 杆" /></label>
          <label><div class="field-label">道路名称</div><a-input v-model="form.road_name" :disabled="saving" placeholder="如 雄楚大道" /></label>
          <label><div class="field-label">道路等级（故障分级关键输入）</div><a-select v-model="form.road_level" :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in ROAD_LEVEL_LABELS" :key="code" :value="code">{{ label }} ({{ code }})</a-option></a-select></label>
          <label><div class="field-label">灯头数量</div><a-input :model-value="Number.isNaN(form.lamp_count) ? '' : String(form.lamp_count)" :input-attrs="{ type: 'number', min: 1 }" :disabled="saving" @input="(value: string) => { form.lamp_count = numericInput(value) }" /></label>
          <label><div class="field-label">经度</div><a-input :model-value="Number.isNaN(form.longitude) ? '' : String(form.longitude)" :input-attrs="{ type: 'number', step: 0.0000001 }" :disabled="saving" @input="(value: string) => { form.longitude = numericInput(value) }" /></label>
          <label><div class="field-label">纬度</div><a-input :model-value="Number.isNaN(form.latitude) ? '' : String(form.latitude)" :input-attrs="{ type: 'number', step: 0.0000001 }" :disabled="saving" @input="(value: string) => { form.latitude = numericInput(value) }" /></label>
          <label><div class="field-label">安装高度 (m，可选)</div><a-input v-model="form.install_height_m" :input-attrs="{ type: 'number', step: 0.1 }" :disabled="saving" /></label>
          <label><div class="field-label">供电方式（纯属性，无控制能力）</div><a-select v-model="form.power_supply_type" :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in POWER_SUPPLY_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
          <label v-if="editing"><div class="field-label">点位状态</div><a-select v-model="form.status" :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in POINT_STATUS_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
          <label class="field-full"><div class="field-label">说明</div><a-textarea v-model="form.description" :disabled="saving" /></label>
        </div>
      </template>
      <template #footer><a-button :disabled="saving" @click="dialogVisible = false">取消</a-button><a-button type="primary" :loading="saving" :disabled="saving" @click="handleSave">保存</a-button></template>
    </AccessibleModal>
  </div>
</template>
