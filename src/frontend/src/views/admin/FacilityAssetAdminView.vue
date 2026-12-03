<script setup lang="ts">
import '@/styles/admin.css'
import { onMounted, ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import {
  createFacilityAssetApi,
  listFacilityAssetsApi,
  updateFacilityAssetApi,
} from '@/api/admin'
import { isApiError } from '@/shared/api'
import {
  ASSET_IMPORTANCE_LABELS,
  ASSET_STATUS_LABELS,
  ASSET_TYPE_LABELS,
} from '@/shared/enums'
import type {
  AssetImportance,
  AssetStatus,
  AssetType,
  FacilityAssetOut,
} from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'

const bannerStore = useErrorBannerStore()
const metadataStore = useMetadataStore()

const assets = ref<FacilityAssetOut[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const loading = ref(false)
const saving = ref(false)
const dialogVisible = ref(false)
const editing = ref<FacilityAssetOut | null>(null)

const filters = ref<{
  lighting_point_id: number | undefined
  asset_type: AssetType | undefined
  importance: AssetImportance | undefined
}>({
  lighting_point_id: undefined,
  asset_type: undefined,
  importance: undefined,
})

const form = ref({
  asset_code: '',
  lighting_point_id: undefined as number | undefined,
  asset_type: 'LUMINAIRE' as AssetType,
  name: '',
  model_spec: '',
  rated_power_w: '150',
  importance: 'NORMAL' as AssetImportance,
  installed_at: '',
  status: 'IN_SERVICE' as AssetStatus,
  description: '',
})

let loadSequence = 0

async function load(targetPage = page.value): Promise<void> {
  page.value = targetPage
  const sequence = ++loadSequence
  loading.value = true
  try {
    const params = {
      lighting_point_id: filters.value.lighting_point_id,
      asset_type: filters.value.asset_type,
      importance: filters.value.importance,
      page: targetPage,
      page_size: pageSize.value,
    }
    while (true) {
      const res = await listFacilityAssetsApi(params, true)
      if (sequence !== loadSequence) return
      const lastPage = Math.max(1, Math.ceil(res.total / params.page_size))
      if (params.page > lastPage) {
        params.page = lastPage
        page.value = lastPage
        continue
      }
      assets.value = res.items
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
  filters.value = { lighting_point_id: undefined, asset_type: undefined, importance: undefined }
  void load(1)
}

function handleModalError(error: unknown): void {
  console.error('打开设施资产弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

function openCreate(): void {
  editing.value = null
  form.value = {
    asset_code: '',
    lighting_point_id: metadataStore.points[0]?.id,
    asset_type: 'LUMINAIRE',
    name: '',
    model_spec: '',
    rated_power_w: '150',
    importance: 'NORMAL',
    installed_at: '',
    status: 'IN_SERVICE',
    description: '',
  }
  dialogVisible.value = true
}

function openEdit(asset: FacilityAssetOut): void {
  editing.value = asset
  form.value = {
    asset_code: asset.asset_code,
    lighting_point_id: asset.lighting_point_id,
    asset_type: asset.asset_type,
    name: asset.name,
    model_spec: asset.model_spec ?? '',
    rated_power_w: asset.rated_power_w === null ? '' : String(asset.rated_power_w),
    importance: asset.importance,
    installed_at: asset.installed_at ?? '',
    status: asset.status,
    description: asset.description ?? '',
  }
  dialogVisible.value = true
}

async function handleSave(): Promise<void> {
  if (!form.value.name.trim()) {
    Message.warning('资产名称必填')
    return
  }
  const powerTrimmed = String(form.value.rated_power_w).trim()
  const parsedPower = powerTrimmed === '' ? null : Number(powerTrimmed)
  if (parsedPower !== null && (Number.isNaN(parsedPower) || parsedPower < 0)) {
    Message.warning('额定功率须为非负数')
    return
  }
  saving.value = true
  try {
    if (editing.value) {
      await updateFacilityAssetApi(editing.value.id, {
        name: form.value.name.trim(),
        asset_type: form.value.asset_type,
        model_spec: form.value.model_spec.trim() || null,
        rated_power_w: parsedPower,
        importance: form.value.importance,
        status: form.value.status,
        description: form.value.description.trim() || null,
      })
      Message.success('资产信息已更新')
    } else {
      if (!form.value.asset_code.trim() || form.value.lighting_point_id === undefined) {
        Message.warning('资产编码与所属点位必填')
        return
      }
      await createFacilityAssetApi({
        asset_code: form.value.asset_code.trim(),
        lighting_point_id: form.value.lighting_point_id,
        asset_type: form.value.asset_type,
        name: form.value.name.trim(),
        model_spec: form.value.model_spec.trim() || null,
        rated_power_w: parsedPower,
        importance: form.value.importance,
        installed_at: form.value.installed_at.trim() || null,
        description: form.value.description.trim() || null,
      })
      Message.success('资产已创建')
    }
    dialogVisible.value = false
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    saving.value = false
  }
}

onMounted(async () => {
  bannerStore.clear()
  try {
    await Promise.all([metadataStore.loadPoints(), load(1)])
  } catch {
    // 全局错误横幅已处理
  }
})
</script>

<template>
  <div class="admin-page admin-page--assets">
    <header class="admin-page-header">
      <div class="admin-heading">
        <h2 class="tomori-page-title">设施资产台账</h2>
        <p class="admin-page-description">围绕照明点位维护设施及备件档案，记录型号、铭牌功率与资产重要度。</p>
      </div>
      <a-button type="primary" @click="openCreate">新增资产</a-button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="asset-filter-title">
      <div class="admin-section-heading">
        <h3 id="asset-filter-title">定位资产</h3>
        <p class="admin-section-hint">按所属点位、资产类型与重要度查询台账。</p>
      </div>
      <div class="filter-row">
        <label class="filter-field filter-field--wide">
          <span class="filter-label">照明点位</span>
          <a-select :model-value="filters.lighting_point_id" placeholder="全部照明点位" allow-clear allow-search @change="(value) => { filters.lighting_point_id = typeof value === 'number' ? value : undefined }">
            <a-option v-for="p in metadataStore.points" :key="p.id" :value="p.id">{{ p.point_code }} · {{ p.name }}</a-option>
          </a-select>
        </label>
        <label class="filter-field filter-field--compact">
          <span class="filter-label">资产类型</span>
          <a-select :model-value="filters.asset_type" placeholder="全部资产类型" allow-clear @change="(value) => { filters.asset_type = value ? value as AssetType : undefined }">
            <a-option v-for="(label, code) in ASSET_TYPE_LABELS" :key="code" :value="code">{{ label }}</a-option>
          </a-select>
        </label>
        <label class="filter-field">
          <span class="filter-label">资产重要度</span>
          <a-select :model-value="filters.importance" placeholder="全部重要度" allow-clear @change="(value) => { filters.importance = value ? value as AssetImportance : undefined }">
            <a-option v-for="(label, code) in ASSET_IMPORTANCE_LABELS" :key="code" :value="code">{{ label }}</a-option>
          </a-select>
        </label>
        <div class="filter-actions">
          <a-button type="primary" :disabled="loading" @click="handleSearch">查询</a-button>
          <a-button @click="handleReset">重置</a-button>
        </div>
      </div>
      <a-alert
        type="info"
        :closable="false"
        show-icon
        title="额定功率仅用于记录铭牌属性与备件信息，不用于能耗、负荷、电费计算或预测。"
        class="admin-notice"
      />
    </section>

    <section class="admin-panel admin-results" aria-labelledby="asset-results-title" :aria-busy="loading">
      <div class="admin-result-header">
        <div class="admin-result-heading">
          <h3 id="asset-results-title">资产明细</h3>
          <p>资产重要度用于故障分级。</p>
        </div>
        <span v-if="!loading" class="admin-result-total">共 <strong>{{ total }}</strong> 项资产</span>
      </div>
      <div class="admin-table-scroll" role="region" aria-label="设施资产台账，可横向滚动查看全部字段与操作" tabindex="0">
        <a-table :data="assets" :loading="loading" :pagination="false" row-key="id" size="medium" :scroll="{ x: 1040 }">
          <template #tr="{ record }"><tr :data-testid="record ? `asset-row-${record.id}` : undefined" /></template>
          <template #columns>
            <a-table-column title="资产编码"><template #cell="{ record }"><code>{{ record.asset_code }}</code></template></a-table-column>
            <a-table-column title="名称" data-index="name" />
            <a-table-column title="所属点位"><template #cell="{ record }"><code>{{ record.point_code || `点位#${record.lighting_point_id}` }}</code></template></a-table-column>
            <a-table-column title="类型"><template #cell="{ record }">{{ ASSET_TYPE_LABELS[(record as FacilityAssetOut).asset_type] }}</template></a-table-column>
            <a-table-column title="型号"><template #cell="{ record }">{{ record.model_spec ?? '—' }}</template></a-table-column>
            <a-table-column title="额定功率（仅铭牌）"><template #cell="{ record }">{{ record.rated_power_w != null ? `${record.rated_power_w} W` : '—' }}</template></a-table-column>
            <a-table-column title="重要度"><template #cell="{ record }"><a-tag size="small" :color="record.importance === 'CRITICAL' ? 'red' : record.importance === 'HIGH' ? 'orange' : 'gray'">{{ ASSET_IMPORTANCE_LABELS[(record as FacilityAssetOut).importance] }}</a-tag></template></a-table-column>
            <a-table-column title="状态"><template #cell="{ record }">{{ ASSET_STATUS_LABELS[(record as FacilityAssetOut).status] }}</template></a-table-column>
            <a-table-column title="操作"><template #cell="{ record }"><a-button size="small" @click="openEdit(record as FacilityAssetOut)">编辑</a-button></template></a-table-column>
          </template>
          <template #empty><strong>暂无资产数据</strong><p>调整筛选条件，或通过“新增资产”录入设施档案。</p></template>
        </a-table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <a-pagination v-model:current="page" :page-size="pageSize" :total="total" show-total @change="(p: number) => load(p)" />
      </div>
    </section>

    <AccessibleModal v-model:visible="dialogVisible" :title="editing ? '编辑设施资产' : '新增设施资产'" width="640px" :render-to-body="false" :mask-closable="!saving" :esc-to-close="!saving" :closable="!saving" @error="handleModalError">
      <template #default="{ popupContainer }">
        <p class="admin-dialog-intro">资产编码与所属照明点位在创建后不可修改。额定功率仅记录铭牌值。</p>
        <div class="dialog-grid">
          <label><div class="field-label">资产编码</div><a-input v-model="form.asset_code" :disabled="Boolean(editing) || saving" placeholder="如 ASSET-LED-001" /></label>
          <label><div class="field-label">所属照明点位</div><a-select v-model="form.lighting_point_id" :popup-container="popupContainer" :disabled="Boolean(editing) || saving" allow-search><a-option v-for="p in metadataStore.points" :key="p.id" :value="p.id">{{ p.point_code }} · {{ p.name }}</a-option></a-select></label>
          <label><div class="field-label">资产类型</div><a-select v-model="form.asset_type" :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in ASSET_TYPE_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
          <label><div class="field-label">资产名称</div><a-input v-model="form.name" :disabled="saving" placeholder="如 150W LED 灯具" /></label>
          <label><div class="field-label">型号规格</div><a-input v-model="form.model_spec" :disabled="saving" placeholder="如 LED-150W-4000K" /></label>
          <label><div class="field-label">额定功率 (W，仅铭牌，不做能耗预测)</div><a-input v-model="form.rated_power_w" :input-attrs="{ type: 'number', min: 0, step: 0.1 }" :disabled="saving" /></label>
          <label><div class="field-label">重要度（分级关键输入）</div><a-select v-model="form.importance" :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in ASSET_IMPORTANCE_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
          <label v-if="!editing"><div class="field-label">安装投运日期（可选）</div><a-input v-model="form.installed_at" :input-attrs="{ type: 'date' }" :disabled="saving" /></label>
          <label v-else><div class="field-label">资产状态</div><a-select v-model="form.status" :popup-container="popupContainer" :disabled="saving"><a-option v-for="(label, code) in ASSET_STATUS_LABELS" :key="code" :value="code">{{ label }}</a-option></a-select></label>
          <label class="field-full"><div class="field-label">说明</div><a-textarea v-model="form.description" :disabled="saving" /></label>
        </div>
      </template>
      <template #footer><a-button :disabled="saving" @click="dialogVisible = false">取消</a-button><a-button type="primary" :loading="saving" :disabled="saving" @click="handleSave">保存</a-button></template>
    </AccessibleModal>
  </div>
</template>
