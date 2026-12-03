import { Button, type ButtonProps } from '@arco-design/web-vue'
import { defineComponent, h, ref, render, watch, type AppContext } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { router } from '@/router'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'

interface ConfirmOptions {
  title?: string
  content: string
  okText?: string
  cancelText?: string
  okButtonProps?: ButtonProps
  preserveAcceptedOnNavigation?: boolean
}

const registrations: Array<{ context: AppContext; pending: Set<() => void> }> = []
export function setConfirmContext(context: AppContext): () => void {
  const current = { context, pending: new Set<() => void>() }
  registrations.push(current)
  const dispose = (): void => {
    const index = registrations.indexOf(current)
    if (index >= 0) registrations.splice(index, 1)
    for (const cancel of current.pending) cancel()
  }
  context.app.onUnmount(dispose)
  return dispose
}

export function confirmAction(options: ConfirmOptions): Promise<boolean> {
  return new Promise((resolve, reject) => {
    const host = document.createElement('div')
    let settled = false
    let decision: boolean | undefined
    let removeRouteGuard = () => {}
    let stopSessionWatch = () => {}
    const current = registrations.at(-1)
    const cancel = (): void => finish(false)
    const finish = (result: boolean, failure?: { error: unknown }): void => {
      if (settled) return
      settled = true
      current?.pending.delete(cancel)
      for (const cleanup of [removeRouteGuard, stopSessionWatch, () => render(null, host), () => host.remove()]) {
        try { cleanup() } catch (error) { failure ??= { error } }
      }
      if (failure) reject(failure.error)
      else resolve(result)
    }
    try {
      if (!current) throw new Error('Confirm app context is not configured')
      current.pending.add(cancel)
      const auth = useAuthStore(pinia)
      const session = auth.sessionGeneration
      removeRouteGuard = router.afterEach((_to, _from, failure) => {
        if (!failure && !(options.preserveAcceptedOnNavigation && decision === true)) finish(false)
      })
      stopSessionWatch = watch(() => auth.sessionGeneration, (next) => {
        if (next !== session) finish(false)
      }, { flush: 'sync' })
      document.body.appendChild(host)
      const dialog = defineComponent({
        setup() {
          const visible = ref(true)
          function choose(result: boolean): void {
            if (decision !== undefined) return
            decision = result
            visible.value = false
          }
          return () => h(AccessibleModal, {
            visible: visible.value,
            title: options.title || '确认操作',
            'onUpdate:visible': (value: boolean) => { if (!value) choose(false) },
            onClose: () => finish(decision === true),
            onError: (error: unknown) => finish(false, { error }),
          }, {
            default: () => h('div', { style: { whiteSpace: 'pre-line' } }, options.content),
            footer: () => [
              h(Button, { onClick: () => choose(false) }, () => options.cancelText || '取消'),
              h(Button, { ...options.okButtonProps, type: 'primary', onClick: () => choose(true) }, () => options.okText || '确定'),
            ],
          })
        },
      })
      const vnode = h(dialog)
      vnode.appContext = current.context
      render(vnode, host)
    } catch (error) {
      finish(false, { error })
    }
  })
}
