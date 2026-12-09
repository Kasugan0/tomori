import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export default defineComponent({ components: { AccessibleModal }, data: () => ({ parent: true, child: false }), template: `<div><AccessibleModal v-model:visible="parent" title="父窗口" :render-to-body="false"><button id="parent-btn">父操作</button></AccessibleModal><AccessibleModal v-model:visible="child" title="子窗口" :render-to-body="false"><button>子操作</button></AccessibleModal></div>` })
