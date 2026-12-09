import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export function createReverseHost(teleport: boolean) {
  return defineComponent({ components: { AccessibleModal }, template: `<AccessibleModal :visible="true" title="逆序父窗口" :render-to-body="${teleport}"><button>父操作</button><AccessibleModal :visible="true" title="逆序子窗口" :render-to-body="${teleport}"><button>子操作</button></AccessibleModal></AccessibleModal>` })
}
