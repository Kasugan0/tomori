import { defineComponent } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

export default defineComponent({ components: { AccessibleModal }, template: `<AccessibleModal :visible="true" title="选择区域" :render-to-body="false" v-slot="{ popupContainer }"><a-select :popup-container="popupContainer" placeholder="选区域"><a-option value="one">东区</a-option></a-select></AccessibleModal>` })
