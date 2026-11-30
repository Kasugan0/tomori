<script setup lang="ts">
import '@/styles/admin.css'
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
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

async function load(targetPage = page.value): Promise<void> {
  page.value = targetPage
  loading.value = true
  try {
    const res = await listFacilityAssetsApi({
      lighting_point_id: filters.value.lighting_point_id,
      asset_type: filters.value.asset_type,
      importance: filters.value.importance,
      page: page.value,
      page_size: pageSize.value,
    })
    assets.value = res.items
    total.value = res.total
  } catch {
    // 全局错误横幅已处理
  } finally {
    loading.value = false
  }
}

function handleSearch(): void {
  void load(1)
}

function handleReset(): void {
  filters.value = { lighting_point_id: undefined, asset_type: undefined, importance: undefined }
  void load(1)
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
    ElMessage.warning('资产名称必填')
    return
  }
  const powerTrimmed = String(form.value.rated_power_w).trim()
  const parsedPower = powerTrimmed === '' ? null : Number(powerTrimmed)
  if (parsedPower !== null && (Number.isNaN(parsedPower) || parsedPower < 0)) {
    ElMessage.warning('额定功率须为非负数')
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
      ElMessage.success('资产信息已更新')
    } else {
      if (!form.value.asset_code.trim() || form.value.lighting_point_id === undefined) {
        ElMessage.warning('资产编码与所属点位必填')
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
      ElMessage.success('资产已创建')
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
      <button type="button" class="tomori-btn tomori-btn--primary" @click="openCreate">新增资产</button>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="asset-filter-title">
      <div class="admin-section-heading">
        <h3 id="asset-filter-title">定位资产</h3>
        <p class="admin-section-hint">按所属点位、资产类型与重要度查询台账。</p>
      </div>
      <div class="filter-row">
        <div class="filter-field filter-field--wide">
          <label id="asset-point-filter-label" class="filter-label">照明点位</label>
          <el-select
            v-model="filters.lighting_point_id"
            placeholder="全部照明点位"
            clearable
            filterable
            :teleported="false"
            aria-label="照明点位"
          >
            <el-option
              v-for="p in metadataStore.points"
              :key="p.id"
              :label="`${p.point_code} · ${p.name}`"
              :value="p.id"
            />
          </el-select>
        </div>
        <div class="filter-field filter-field--compact">
          <label id="asset-type-filter-label" class="filter-label">资产类型</label>
          <el-select v-model="filters.asset_type" placeholder="全部资产类型" clearable :teleported="false" aria-label="资产类型">
            <el-option
              v-for="(label, code) in ASSET_TYPE_LABELS"
              :key="code"
              :label="label"
              :value="code"
            />
          </el-select>
        </div>
        <div class="filter-field">
          <label id="asset-importance-filter-label" class="filter-label">资产重要度</label>
          <el-select v-model="filters.importance" placeholder="全部重要度" clearable :teleported="false" aria-label="资产重要度">
            <el-option
              v-for="(label, code) in ASSET_IMPORTANCE_LABELS"
              :key="code"
              :label="label"
              :value="code"
            />
          </el-select>
        </div>
        <div class="filter-actions">
          <button type="button" class="tomori-btn tomori-btn--primary" :disabled="loading" @click="handleSearch">查询</button>
          <button type="button" class="tomori-btn" @click="handleReset">重置</button>
        </div>
      </div>
      <el-alert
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
        <table class="data-table">
          <thead>
            <tr>
              <th scope="col">资产编码</th>
              <th scope="col">名称</th>
              <th scope="col">所属点位</th>
              <th scope="col">类型</th>
              <th scope="col">型号</th>
              <th scope="col">额定功率（仅铭牌）</th>
              <th scope="col">重要度</th>
              <th scope="col">状态</th>
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td colspan="9" class="admin-table-state" role="status">正在加载资产台账…</td>
            </tr>
            <tr v-else-if="assets.length === 0">
              <td colspan="9" class="admin-table-state"><strong>暂无资产数据</strong><p>调整筛选条件，或通过“新增资产”录入设施档案。</p></td>
            </tr>
            <tr v-for="asset in assets" v-else :key="asset.id" :data-testid="`asset-row-${asset.id}`">
              <td><code>{{ asset.asset_code }}</code></td>
              <td class="cell-primary">{{ asset.name }}</td>
              <td><code>{{ asset.point_code || `点位#${asset.lighting_point_id}` }}</code></td>
              <td>{{ ASSET_TYPE_LABELS[asset.asset_type] }}</td>
              <td>{{ asset.model_spec ?? '—' }}</td>
              <td class="numeric">{{ asset.rated_power_w !== null && asset.rated_power_w !== undefined ? `${asset.rated_power_w} W` : '—' }}</td>
              <td>
                <el-tag
                  size="small"
                  :type="asset.importance === 'CRITICAL' ? 'danger' : asset.importance === 'HIGH' ? 'warning' : 'info'"
                >
                  {{ ASSET_IMPORTANCE_LABELS[asset.importance] }}
                </el-tag>
              </td>
              <td>{{ ASSET_STATUS_LABELS[asset.status] }}</td>
              <td>
                <button type="button" class="tomori-btn admin-row-action" @click="openEdit(asset)">编辑</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="total > pageSize" class="admin-pagination">
        <el-pagination
          v-model:current-page="page"
          :page-size="pageSize"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="(p: number) => load(p)"
        />
      </div>
    </section>

    <el-dialog
      v-model="dialogVisible"
      :title="editing ? '编辑设施资产' : '新增设施资产'"
      width="640px"
      :teleported="false"
    >
      <p class="admin-dialog-intro">资产编码与所属照明点位在创建后不可修改。额定功率仅记录铭牌值。</p>
      <div class="dialog-grid">
        <label>
          <div class="field-label">资产编码</div>
          <input v-model="form.asset_code" class="tomori-input" :disabled="Boolean(editing)" placeholder="如 ASSET-LED-001" />
        </label>
        <div>
          <div id="asset-form-point-label" class="field-label">所属照明点位</div>
          <el-select
            v-model="form.lighting_point_id"
            :teleported="false"
            :disabled="Boolean(editing)"
            style="width: 100%"
            filterable
            aria-label="所属照明点位"
          >
            <el-option
              v-for="p in metadataStore.points"
              :key="p.id"
              :label="`${p.point_code} · ${p.name}`"
              :value="p.id"
            />
          </el-select>
        </div>
        <div>
          <div id="asset-form-type-label" class="field-label">资产类型</div>
          <el-select v-model="form.asset_type" :teleported="false" style="width: 100%" aria-label="资产类型">
            <el-option
              v-for="(label, code) in ASSET_TYPE_LABELS"
              :key="code"
              :label="label"
              :value="code"
            />
          </el-select>
        </div>
        <label>
          <div class="field-label">资产名称</div>
          <input v-model="form.name" class="tomori-input" placeholder="如 150W LED 灯具" />
        </label>
        <label>
          <div class="field-label">型号规格</div>
          <input v-model="form.model_spec" class="tomori-input" placeholder="如 LED-150W-4000K" />
        </label>
        <label>
          <div class="field-label">额定功率 (W，仅铭牌，不做能耗预测)</div>
          <input v-model="form.rated_power_w" type="number" min="0" step="0.1" class="tomori-input" />
        </label>
        <div>
          <div id="asset-form-importance-label" class="field-label">重要度（分级关键输入）</div>
          <el-select v-model="form.importance" :teleported="false" style="width: 100%" aria-label="重要度（分级关键输入）">
            <el-option
              v-for="(label, code) in ASSET_IMPORTANCE_LABELS"
              :key="code"
              :label="label"
              :value="code"
            />
          </el-select>
        </div>
        <label v-if="!editing">
          <div class="field-label">安装投运日期（可选）</div>
          <input v-model="form.installed_at" type="date" class="tomori-input" />
        </label>
        <div v-else>
          <div id="asset-form-status-label" class="field-label">资产状态</div>
          <el-select v-model="form.status" :teleported="false" style="width: 100%" aria-label="资产状态">
            <el-option
              v-for="(label, code) in ASSET_STATUS_LABELS"
              :key="code"
              :label="label"
              :value="code"
            />
          </el-select>
        </div>
        <label class="field-full">
          <div class="field-label">说明</div>
          <textarea v-model="form.description" class="tomori-textarea" />
        </label>
      </div>
      <template #footer>
        <button type="button" class="tomori-btn" @click="dialogVisible = false">取消</button>
        <button type="button" class="tomori-btn tomori-btn--primary" :disabled="saving" @click="handleSave">保存</button>
      </template>
    </el-dialog>
  </div>
</template>
