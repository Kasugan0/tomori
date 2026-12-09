<script setup lang="ts">
import '@/styles/admin.css'
import { computed, onMounted, ref } from 'vue'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { createRegionApi, listRegionsApi, updateRegionApi } from '@/api/admin'
import { isApiError } from '@/shared/api'
import { formatDateTime } from '@/shared/format'
import type { MaintenanceRegionOut } from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'

const bannerStore = useErrorBannerStore()
const metadataStore = useMetadataStore()

const regions = ref<MaintenanceRegionOut[]>([])
const loading = ref(false)
const saving = ref(false)
const togglingId = ref<number | null>(null)
const dialogVisible = ref(false)
const editing = ref<MaintenanceRegionOut | null>(null)

const filterKeyword = ref('')
const filterActive = ref<'all' | 'active' | 'inactive'>('all')

const form = ref({
  region_code: '',
  name: '',
  parent_region_id: null as number | null,
  level: 3,
  description: '',
  is_active: true,
})

const regionMap = computed(() => {
  const map = new Map<number, MaintenanceRegionOut>()
  for (const r of regions.value) {
    map.set(r.id, r)
  }
  return map
})

const parentCandidates = computed(() => {
  if (!editing.value) return regions.value
  return regions.value.filter((r) => r.id !== editing.value?.id)
})

const filteredRegions = computed(() => {
  const kw = filterKeyword.value.trim().toLowerCase()
  return regions.value.filter((r) => {
    if (filterActive.value === 'active' && !r.is_active) return false
    if (filterActive.value === 'inactive' && r.is_active) return false
    if (kw) {
      return (
        r.region_code.toLowerCase().includes(kw) ||
        r.name.toLowerCase().includes(kw) ||
        (r.description ?? '').toLowerCase().includes(kw)
      )
    }
    return true
  })
})

async function load(): Promise<void> {
  loading.value = true
  try {
    regions.value = await listRegionsApi({ flat: true })
    metadataStore.regions = regions.value
  } catch {
    // 全局错误横幅已处理
  } finally {
    loading.value = false
  }
}

function handleModalError(error: unknown): void {
  console.error('打开区域编辑弹窗失败', error)
  Message.error('弹窗打开失败，请重试')
}

function openCreate(): void {
  editing.value = null
  form.value = {
    region_code: '',
    name: '',
    parent_region_id: null,
    level: 3,
    description: '',
    is_active: true,
  }
  dialogVisible.value = true
}

function openEdit(region: MaintenanceRegionOut): void {
  editing.value = region
  form.value = {
    region_code: region.region_code,
    name: region.name,
    parent_region_id: region.parent_region_id,
    level: region.level,
    description: region.description ?? '',
    is_active: region.is_active,
  }
  dialogVisible.value = true
}

async function handleSave(): Promise<void> {
  if (!form.value.name.trim()) {
    Message.warning('区域名称必填')
    return
  }
  if (!Number.isInteger(form.value.level) || form.value.level < 1 || form.value.level > 3) {
    Message.warning('区域层级必须为 1 至 3 的整数')
    return
  }
  saving.value = true
  try {
    if (editing.value) {
      await updateRegionApi(editing.value.id, {
        name: form.value.name.trim(),
        parent_region_id: form.value.parent_region_id,
        level: form.value.level,
        description: form.value.description.trim() || null,
        is_active: form.value.is_active,
      })
      Message.success('区域信息已更新')
    } else {
      if (!form.value.region_code.trim()) {
        Message.warning('区域编码必填')
        return
      }
      await createRegionApi({
        region_code: form.value.region_code.trim(),
        name: form.value.name.trim(),
        parent_region_id: form.value.parent_region_id,
        level: form.value.level,
        description: form.value.description.trim() || null,
      })
      Message.success('区域已创建')
    }
    dialogVisible.value = false
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    saving.value = false
  }
}

async function toggleActive(region: MaintenanceRegionOut): Promise<void> {
  togglingId.value = region.id
  try {
    await updateRegionApi(region.id, { is_active: !region.is_active })
    Message.success(region.is_active ? `已停用 ${region.name}` : `已启用 ${region.name}`)
    await load()
  } catch (err: unknown) {
    if (isApiError(err)) bannerStore.showFromApiError(err)
  } finally {
    togglingId.value = null
  }
}

onMounted(() => {
  bannerStore.clear()
  void load()
})
</script>

<template>
  <div class="admin-page admin-page--regions">
    <header class="admin-page-header">
      <div class="admin-heading">
        <h2 class="tomori-page-title">运维区域档案管理</h2>
        <p class="admin-page-description">维护片区、道路与路段的归属关系，管理可用于派单的运维区域。</p>
      </div>
      <div class="admin-header-actions">
        <a-button :loading="loading" :disabled="loading" @click="load">刷新</a-button>
        <a-button type="primary" @click="openCreate">新增区域</a-button>
      </div>
    </header>

    <section class="admin-panel admin-filters" aria-labelledby="region-filter-title">
      <div class="admin-section-heading">
        <h3 id="region-filter-title">查找区域</h3>
        <p class="admin-section-hint">输入关键词或切换状态，即时筛选当前区域目录。</p>
      </div>
      <div class="filter-row">
        <div class="filter-field filter-field--wide">
          <label class="filter-label" for="region-keyword">区域关键词</label>
          <a-input v-model="filterKeyword" :input-attrs="{ id: 'region-keyword' }" placeholder="区域编码 / 名称 / 说明" />
        </div>
        <label class="filter-field filter-field--compact">
          <span class="filter-label">区域状态</span>
          <a-select v-model="filterActive">
            <a-option value="all">全部状态</a-option>
            <a-option value="active">仅启用</a-option>
            <a-option value="inactive">仅停用</a-option>
          </a-select>
        </label>
      </div>
    </section>

    <section class="admin-panel admin-results" aria-labelledby="region-results-title" :aria-busy="loading">
      <div class="admin-result-header">
        <div class="admin-result-heading">
          <h3 id="region-results-title">区域目录</h3>
          <p>停用区域后，禁止向该区域新派单。</p>
        </div>
        <span v-if="!loading" class="admin-result-total">显示 <strong>{{ filteredRegions.length }}</strong> / {{ regions.length }} 个区域</span>
      </div>
      <div class="admin-table-scroll" role="region" aria-label="区域目录，可横向滚动查看全部字段与操作" tabindex="0">
        <a-table :data="filteredRegions" :loading="loading" :pagination="false" row-key="id" size="medium" :scroll="{ x: 1040 }">
          <template #tr="{ record }"><tr :data-testid="record ? `region-row-${record.id}` : undefined" /></template>
          <template #columns>
            <a-table-column title="区域编码"><template #cell="{ record }"><code>{{ record.region_code }}</code></template></a-table-column>
            <a-table-column title="区域名称" data-index="name" />
            <a-table-column title="层级" data-index="level" />
            <a-table-column title="父区域"><template #cell="{ record }">{{ record.parent_region_id ? regionMap.get(record.parent_region_id)?.name || `#${record.parent_region_id}` : '—' }}</template></a-table-column>
            <a-table-column title="状态"><template #cell="{ record }"><a-tag :color="record.is_active ? 'green' : 'gray'" size="small">{{ record.is_active ? '启用' : '停用' }}</a-tag></template></a-table-column>
            <a-table-column title="说明"><template #cell="{ record }">{{ record.description || '—' }}</template></a-table-column>
            <a-table-column title="创建时间"><template #cell="{ record }">{{ formatDateTime(record.created_at) }}</template></a-table-column>
            <a-table-column title="操作"><template #cell="{ record }"><div class="row-actions"><a-button size="small" @click="openEdit(record as MaintenanceRegionOut)">编辑</a-button><a-button size="small" :status="record.is_active ? 'danger' : 'success'" :disabled="togglingId === record.id" @click="toggleActive(record as MaintenanceRegionOut)">{{ record.is_active ? '停用' : '启用' }}</a-button></div></template></a-table-column>
          </template>
          <template #empty><strong>暂无区域数据</strong><p>调整关键词或区域状态，或通过“新增区域”建立档案。</p></template>
        </a-table>
      </div>
    </section>

    <AccessibleModal
      v-model:visible="dialogVisible"
      :title="editing ? '编辑运维区域' : '新增运维区域'"
      width="520px"
      :render-to-body="false"
      :mask-closable="!saving"
      :esc-to-close="!saving"
      :closable="!saving"
      @error="handleModalError"
    >
      <template #default="{ popupContainer }">
        <p class="admin-dialog-intro">区域层级用于组织片区、道路与路段；区域编码创建后不可修改。</p>
        <div class="dialog-grid dialog-grid--single">
          <label>
            <div class="field-label">区域编码</div>
            <a-input v-model="form.region_code" :disabled="Boolean(editing) || saving" placeholder="如 WH-HGY-01" />
          </label>
          <label>
            <div class="field-label">区域名称</div>
            <a-input v-model="form.name" :disabled="saving" placeholder="如 洪山区-虎泉街" />
          </label>
          <label>
            <div class="field-label">层级（1 片区 / 2 道路 / 3 路段）</div>
            <a-input :model-value="Number.isNaN(form.level) ? '' : String(form.level)" :input-attrs="{ type: 'number', min: 1, max: 3, step: 1 }" :disabled="saving" @input="(value: string) => { form.level = value.trim() === '' ? NaN : Number(value) }" />
          </label>
          <label>
            <span class="field-label">上级区域（可选）</span>
            <a-select
              :model-value="form.parent_region_id ?? undefined"
              allow-clear
              :disabled="saving"
              :popup-container="popupContainer"
              placeholder="无上级区域"
              @change="(value) => { form.parent_region_id = typeof value === 'number' ? value : null }"
            >
              <a-option v-for="cand in parentCandidates" :key="cand.id" :value="cand.id">{{ cand.name }} ({{ cand.region_code }})</a-option>
            </a-select>
          </label>
          <label>
            <div class="field-label">说明</div>
            <a-textarea v-model="form.description" :disabled="saving" />
          </label>
          <a-checkbox v-if="editing" v-model="form.is_active" :disabled="saving">启用该区域（停用后禁止向此区域新派单）</a-checkbox>
        </div>
      </template>
      <template #footer>
        <a-button :disabled="saving" @click="dialogVisible = false">取消</a-button>
        <a-button type="primary" :loading="saving" :disabled="saving" @click="handleSave">保存</a-button>
      </template>
    </AccessibleModal>
  </div>
</template>
