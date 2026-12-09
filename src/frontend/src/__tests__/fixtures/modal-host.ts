import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export default defineComponent({
  components: { AccessibleModal },
  data: () => ({ visible: false }),
  template: `<div><button id="launch" @click="visible = true">打开</button>
    <AccessibleModal v-model:visible="visible" title="区域设置" :render-to-body="false">
      <button id="first">第一项</button><button id="last">最后一项</button>
    </AccessibleModal></div>`,
})
