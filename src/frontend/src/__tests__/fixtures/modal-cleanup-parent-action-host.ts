import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export default defineComponent({ components: { AccessibleModal }, data: () => ({ child: false }), template: `<div><AccessibleModal :visible="true" title="父窗口"><button id="parent-action">父操作</button></AccessibleModal><AccessibleModal v-if="child" :visible="true" title="子窗口"><button>子操作</button></AccessibleModal></div>` })
