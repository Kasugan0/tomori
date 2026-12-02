import { ref, watch } from 'vue'
import { useAuthStore } from '@/stores/auth'
import { defineStore } from 'pinia'
import { listFacilityAssetsApi, listLightingPointsApi, listRegionsApi } from '@/api/admin'
import { listAccountsApi } from '@/api/auth'
import { fetchAllPages } from '@/shared/pagination'
import type {
  AccountOut,
  FacilityAssetOut,
  LightingPointOut,
  MaintenanceRegionOut,
} from '@/shared/types'

export const useMetadataStore = defineStore('metadata', () => {
  const regions = ref<MaintenanceRegionOut[]>([])
  const points = ref<LightingPointOut[]>([])
  const assets = ref<FacilityAssetOut[]>([])
  const accounts = ref<AccountOut[]>([])

  const auth = useAuthStore()
  const latestLoad = { regions: 0, points: 0, assets: 0, accounts: 0 }
  watch(() => auth.sessionGeneration, () => {
    regions.value = []
    points.value = []
    assets.value = []
    accounts.value = []
  }, { flush: 'sync' })

  async function loadRegions(): Promise<MaintenanceRegionOut[]> {
    const session = auth.sessionGeneration
    const request = ++latestLoad.regions
    const result = await listRegionsApi({ flat: true })
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    if (request !== latestLoad.regions) throw new Error('STALE_METADATA_RESPONSE')
    regions.value = result
    return result
  }

  async function loadPoints(regionId?: number): Promise<LightingPointOut[]> {
    const session = auth.sessionGeneration
    const request = ++latestLoad.points
    const result = await fetchAllPages((page, pageSize) => {
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
      return listLightingPointsApi({ region_id: regionId, page, page_size: pageSize })
    })
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    if (request !== latestLoad.points) throw new Error('STALE_METADATA_RESPONSE')
    points.value = result
    return result
  }

  async function loadAssets(lightingPointId?: number): Promise<FacilityAssetOut[]> {
    const session = auth.sessionGeneration
    const request = ++latestLoad.assets
    const result = await fetchAllPages((page, pageSize) => {
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
      return listFacilityAssetsApi({ lighting_point_id: lightingPointId, page, page_size: pageSize })
    })
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    if (request !== latestLoad.assets) throw new Error('STALE_METADATA_RESPONSE')
    assets.value = result
    return result
  }

  async function loadAccounts(): Promise<AccountOut[]> {
    const session = auth.sessionGeneration
    const request = ++latestLoad.accounts
    const result = await fetchAllPages((page, pageSize) => {
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
      return listAccountsApi({ page, page_size: pageSize })
    })
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    if (request !== latestLoad.accounts) throw new Error('STALE_METADATA_RESPONSE')
    accounts.value = result
    return result
  }

  return {
    regions,
    points,
    assets,
    accounts,
    loadRegions,
    loadPoints,
    loadAssets,
    loadAccounts,
  }
})
