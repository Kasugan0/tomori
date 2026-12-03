<script lang="ts">
import type { FocusTrap } from 'focus-trap'
const modalTrapStack: FocusTrap[] = []
const modalOwners: Array<{ activate: () => void }> = []
</script>

<script setup lang="ts">
import { onBeforeUnmount, watch } from 'vue'
import { createFocusTrap } from 'focus-trap'

const props = defineProps<{ visible: boolean; title: string }>()
const emit = defineEmits<{ 'update:visible': [value: boolean]; close: []; error: [error: unknown] }>()
defineOptions({ inheritAttrs: false })

const id = `accessible-modal-${Math.random().toString(36).slice(2)}`
let trap: FocusTrap | undefined
let returnTarget: HTMLElement | null = null
let opened = false
const owner = { activate: activateTrap }

function removeOwner(): void {
  const index = modalOwners.indexOf(owner)
  if (index >= 0) modalOwners.splice(index, 1)
  modalOwners.at(-1)?.activate()
}

watch(() => props.visible, (visible) => {
  if (visible && !modalOwners.includes(owner)) {
    returnTarget = document.activeElement instanceof HTMLElement ? document.activeElement : null
    modalOwners.push(owner)
  }
}, { immediate: true, flush: 'sync' })

function handleOpen(): void {
  opened = true
  activateTrap()
}

function activateTrap(): void {
  if (!opened || !props.visible || trap?.active || modalOwners.at(-1) !== owner) return
  try {
    const container = document.getElementById(id)
    if (!container) throw new Error('Modal container not found')
    trap = createFocusTrap(container, {
      trapStack: modalTrapStack,
      fallbackFocus: container,
      escapeDeactivates: false,
      clickOutsideDeactivates: false,
      delayInitialFocus: false,
      delayReturnFocus: false,
      setReturnFocus: () => returnTarget?.isConnected ? returnTarget : false,
    })
    trap.activate()
  } catch (error) {
    const cleanupErrors = cleanup(false)
    emit('update:visible', false)
    emit('error', error)
    cleanupErrors.forEach(cleanupError => emit('error', cleanupError))
  }
}

function cleanup(returnFocus: boolean): unknown[] {
  const errors: unknown[] = []
  const currentTrap = trap
  try {
    currentTrap?.deactivate({ returnFocus: returnFocus && !currentTrap.paused })
  } catch (error) {
    errors.push(error)
    if (currentTrap?.active) {
      try { currentTrap.deactivate({ returnFocus: false }) } catch (retryError) { errors.push(retryError) }
    }
  }
  trap = undefined
  opened = false
  try { removeOwner() } catch (error) { errors.push(error) }
  return errors
}

function handleClose(): void {
  if (props.visible) return
  const errors = cleanup(true)
  if (errors.length) errors.forEach(error => emit('error', error))
  else emit('close')
}

onBeforeUnmount(() => {
  const errors = cleanup(true)
  if (errors.length) {
    errors.slice(1).forEach(error => emit('error', error))
    throw errors[0]
  }
})
</script>

<template>
  <a-modal
    v-bind="$attrs"
    :id="id"
    :visible="visible"
    :title="title"
    role="dialog"
    aria-modal="true"
    :aria-label="title"
    tabindex="-1"
    @update:visible="emit('update:visible', $event)"
    @open="handleOpen"
    @close="handleClose"
  >
    <slot :popup-container="`#${id}`" />
    <template v-if="$slots.title" #title><slot name="title" /></template>
    <template v-if="$slots.footer" #footer><slot name="footer" /></template>
  </a-modal>
</template>
