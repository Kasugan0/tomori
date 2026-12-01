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
}

let appContext: AppContext | undefined
export function setConfirmContext(context: AppContext): void { appContext = context }

export function confirmAction(options: ConfirmOptions): Promise<boolean> {
  return new Promise((resolve, reject) => {
    const host = document.createElement('div')
    let settled = false
    let removeRouteGuard = () => {}
    let stopSessionWatch = () => {}
    const finish = (result: boolean, error?: unknown): void => {
      if (settled) return
      settled = true
      try {
        removeRouteGuard()
        stopSessionWatch()
        render(null, host)
      } catch (cleanupError) {
        error ??= cleanupError
      } finally {
        host.remove()
      }
      if (error !== undefined) reject(error)
      else resolve(result)
    }
    try {
      if (!appContext) throw new Error('Confirm app context is not configured')
      const auth = useAuthStore(pinia)
      const session = auth.sessionGeneration
      removeRouteGuard = router.afterEach((_to, _from, failure) => { if (!failure) finish(false) })
      stopSessionWatch = watch(() => auth.sessionGeneration, (next) => {
        if (next !== session) finish(false)
      }, { flush: 'sync' })
      document.body.appendChild(host)
      const dialog = defineComponent({
        setup() {
          const visible = ref(true)
          let decision: boolean | undefined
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
            onError: (error: unknown) => finish(false, error),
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
      if (appContext) vnode.appContext = appContext
      render(vnode, host)
    } catch (error) {
      finish(false, error)
    }
  })
}
