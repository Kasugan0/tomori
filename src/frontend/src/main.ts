import { createApp } from 'vue'
import ArcoVue from '@arco-design/web-vue'
import '@arco-design/web-vue/dist/arco.css'
import './style.css'
import App from './App.vue'
import { router } from './router'
import { pinia } from './stores/pinia'
import { registerUnauthorizedHandler } from './shared/api'
import { setConfirmContext } from './shared/confirm'

const app = createApp(App)

app.use(pinia)
app.use(router)
app.use(ArcoVue)
setConfirmContext(app._context)

const unregisterUnauthorizedHandler = registerUnauthorizedHandler(() => {
  const current = router.currentRoute.value.fullPath
  if (!current.startsWith('/login')) {
    void router.replace({ path: '/login', query: { redirect: current } })
  }
})
app.onUnmount(unregisterUnauthorizedHandler)

app.mount('#app')
