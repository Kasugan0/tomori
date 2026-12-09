<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { TICKET_STATUS_META } from '@/shared/enums'
import type { TicketStatus } from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'

const router = useRouter()
const bannerStore = useErrorBannerStore()

const existingStatusLabel = computed(() => {
  const status = bannerStore.banner?.conflict?.existingStatus
  if (!status) return ''
  return TICKET_STATUS_META[status as TicketStatus]?.label ?? status
})

function navigateConflict(ticketId: number): void {
  bannerStore.clear()
  void router.push(`/tickets/${ticketId}`)
}
</script>

<template>
  <div v-if="bannerStore.banner" style="margin-bottom: 16px">
    <a-alert
      data-testid="error-banner"
      :data-http-status="String(bannerStore.banner.httpStatus)"
      :data-code="bannerStore.banner.code"
      :data-reason="bannerStore.banner.reason || undefined"
      :type="bannerStore.banner.variant"
      :closable="false"
      show-icon
    >
      <template #title>
        <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; width: 100%">
          <div>
            <strong data-testid="error-banner-code" style="margin-right: 8px">{{ bannerStore.banner.code }}</strong>
            <span data-testid="error-banner-message">{{ bannerStore.banner.message }}</span>
          </div>
          <a-button
            size="small"
            data-testid="error-banner-close"
            @click="bannerStore.clear()"
          >
            关闭
          </a-button>
        </div>
      </template>

      <div v-if="bannerStore.banner.conflict" style="margin-top: 8px">
        <a
          data-testid="conflict-existing-workorder-link"
          :href="`/tickets/${bannerStore.banner.conflict.existingTicketId}`"
          style="color: rgb(var(--primary-6)); font-weight: 600; text-decoration: underline"
          @click.prevent="navigateConflict(bannerStore.banner.conflict.existingTicketId)"
        >
          查看既有工单 #{{ bannerStore.banner.conflict.existingTicketNo }}
          <span v-if="existingStatusLabel">· {{ existingStatusLabel }}</span>
        </a>
      </div>
    </a-alert>
  </div>
</template>
