<script setup lang="ts">
import '@/styles/admin.css'
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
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
    ElMessage.warning('区域名称必填')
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
      ElMessage.success('区域信息已更新')
    } else {
      if (!form.value.region_code.trim()) {
        ElMessage.warning('区域编码必填')
        return
      }
      await createRegionApi({
        region_code: form.value.region_code.trim(),
        name: form.value.name.trim(),
        parent_region_id: form.value.parent_region_id,
        level: form.value.level,
        description: form.value.description.trim() || null,
      })
      ElMessage.success('区域已创建')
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
    ElMessage.success(region.is_active ? `已停用 ${region.name}` : `已启用 ${region.name}`)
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
        <button type="button" class="tomori-btn" :disabled="loading" @click="load">刷新</button>
        <button type="button" class="tomori-btn tomori-btn--primary" @click="openCreate">新增区域</button>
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
          <input
            id="region-keyword"
            v-model="filterKeyword"
            type="text"
            class="tomori-input"
            placeholder="区域编码 / 名称 / 说明"
          />
        </div>
        <div class="filter-field filter-field--compact">
          <label id="region-active-label" class="filter-label">区域状态</label>
          <el-select v-model="filterActive" :teleported="false" aria-label="区域状态">
            <el-option label="全部状态" value="all" />
            <el-option label="仅启用" value="active" />
            <el-option label="仅停用" value="inactive" />
          </el-select>
        </div>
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
        <table class="data-table">
          <thead>
            <tr>
              <th scope="col">区域编码</th>
              <th scope="col">区域名称</th>
              <th scope="col">层级</th>
              <th scope="col">父区域</th>
              <th scope="col">状态</th>
              <th scope="col">说明</th>
              <th scope="col">创建时间</th>
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td colspan="8" class="admin-table-state" role="status">正在加载区域目录…</td>
            </tr>
            <tr v-else-if="filteredRegions.length === 0">
              <td colspan="8" class="admin-table-state"><strong>暂无区域数据</strong><p>调整关键词或区域状态，或通过“新增区域”建立档案。</p></td>
            </tr>
            <tr
              v-for="region in filteredRegions"
              v-else
              :key="region.id"
              :data-testid="`region-row-${region.id}`"
            >
              <td><code>{{ region.region_code }}</code></td>
              <td class="cell-primary">{{ region.name }}</td>
              <td class="numeric">{{ region.level }}</td>
              <td>
                <span v-if="region.parent_region_id">
                  {{ regionMap.get(region.parent_region_id)?.name || `#${region.parent_region_id}` }}
                </span>
                <span v-else>—</span>
              </td>
              <td>
                <el-tag :type="region.is_active ? 'success' : 'info'" size="small">
                  {{ region.is_active ? '启用' : '停用' }}
                </el-tag>
              </td>
              <td class="cell-description">{{ region.description || '—' }}</td>
              <td class="timestamp">{{ formatDateTime(region.created_at) }}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="tomori-btn admin-row-action" @click="openEdit(region)">编辑</button>
                  <button
                    type="button"
                    class="tomori-btn admin-row-action"
                    :class="region.is_active ? 'tomori-btn--danger' : 'tomori-btn--success'"
                    :disabled="togglingId === region.id"
                    @click="toggleActive(region)"
                  >
                    {{ region.is_active ? '停用' : '启用' }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <el-dialog
      v-model="dialogVisible"
      :title="editing ? '编辑运维区域' : '新增运维区域'"
      width="520px"
      :teleported="false"
    >
      <p class="admin-dialog-intro">区域层级用于组织片区、道路与路段；区域编码创建后不可修改。</p>
      <div class="dialog-grid dialog-grid--single">
        <label>
          <div class="field-label">区域编码</div>
          <input v-model="form.region_code" class="tomori-input" :disabled="Boolean(editing)" placeholder="如 WH-HGY-01" />
        </label>
        <label>
          <div class="field-label">区域名称</div>
          <input v-model="form.name" class="tomori-input" placeholder="如 洪山区-虎泉街" />
        </label>
        <label>
          <div class="field-label">层级（1 片区 / 2 道路 / 3 路段）</div>
          <input v-model.number="form.level" type="number" min="1" max="3" class="tomori-input" />
        </label>
        <div>
          <div id="region-parent-label" class="field-label">上级区域（可选）</div>
          <el-select
            v-model="form.parent_region_id"
            :teleported="false"
            clearable
            placeholder="无上级区域"
            aria-label="上级区域（可选）"
            style="width: 100%"
          >
            <el-option
              v-for="cand in parentCandidates"
              :key="cand.id"
              :label="`${cand.name} (${cand.region_code})`"
              :value="cand.id"
            />
          </el-select>
        </div>
        <label>
          <div class="field-label">说明</div>
          <textarea v-model="form.description" class="tomori-textarea" />
        </label>
        <label v-if="editing" class="tomori-checkbox-label">
          <input v-model="form.is_active" type="checkbox" class="tomori-checkbox" />
          <span>启用该区域（停用后禁止向此区域新派单）</span>
        </label>
      </div>
      <template #footer>
        <button type="button" class="tomori-btn" @click="dialogVisible = false">取消</button>
        <button type="button" class="tomori-btn tomori-btn--primary" :disabled="saving" @click="handleSave">
          保存
        </button>
      </template>
    </el-dialog>
  </div>
</template>
