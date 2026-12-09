import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export default defineComponent({ components: { AccessibleModal }, data: () => ({ parent: true, child: false }), template: `<AccessibleModal :visible="parent" title="父窗口" :render-to-body="false"><button id="child-open" @click="child = true">打开子窗口</button><AccessibleModal v-model:visible="child" title="子窗口" :render-to-body="false"><button id="child-action">子操作</button></AccessibleModal></AccessibleModal>` })
