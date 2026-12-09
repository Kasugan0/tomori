import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export default defineComponent({ components: { AccessibleModal }, data: () => ({ parent: true }), template: `<div><AccessibleModal v-if="parent" :visible="true" title="后台窗口"><button>后台</button></AccessibleModal><AccessibleModal :visible="true" title="前台窗口"><button id="top-action">前台</button></AccessibleModal></div>` })
