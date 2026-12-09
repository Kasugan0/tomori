import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export default defineComponent({ components: { AccessibleModal }, data: () => ({ visible: false }), template: `<div><button id="first-trigger" @click="visible = true">首次打开</button><button id="second-trigger" @click="visible = true">再次打开</button><AccessibleModal v-model:visible="visible" title="重开窗口" :render-to-body="false"><button>弹窗操作</button></AccessibleModal></div>` })
