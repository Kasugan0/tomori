import { fileURLToPath, URL } from 'node:url'
import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

const arcoES = /(?:^|\/)node_modules\/@arco-design\/web-vue\/es\/([^/]+)(?:\/|$)/
const foundation = new Set('_components _hooks _utils _virtual button config-provider form grid icon input input-tag locale tag tooltip trigger'.split(' '))
const calendar = new Set(['calendar', 'date-picker', 'time-picker'])
const table = new Set(['table'])
const dirTest = (dirs: Set<string>) => (id: string) => dirs.has(arcoES.exec(id)?.[1] ?? '')
const isEntry = (dir: string) => dir === 'tree-select' || dir.endsWith('.js')

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const host = env.VITE_HOST || env.FRONTEND_HOST || process.env.FRONTEND_HOST || '127.0.0.1'
  const rawPort = env.VITE_PORT || env.FRONTEND_PORT || process.env.FRONTEND_PORT || '15173'
  const port = Number.parseInt(rawPort, 10) || 15173
  const backendPort = env.VITE_BACKEND_PORT || env.BACKEND_PORT || process.env.BACKEND_PORT || '18141'
  const apiTarget = env.VITE_API_TARGET || process.env.VITE_API_TARGET || `http://127.0.0.1:${backendPort}`

  return {
    cacheDir: process.env.VITE_CACHE_DIR || undefined,
    plugins: [vue()],
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
      },
    },
    build: {
      rolldownOptions: {
        output: {
          codeSplitting: {
            includeDependenciesRecursively: true,
            groups: [
              { name: 'vue-runtime', priority: 70, test: /\/node_modules\/(?:vue|@vue\/(?:shared|reactivity|runtime-core|runtime-dom))\// },
              { name: 'arco-foundation', priority: 60, test: dirTest(foundation) },
              {
                name: 'arco-components', priority: 40,
                test: (id) => {
                  const dir = arcoES.exec(id)?.[1]
                  return !!dir && !foundation.has(dir) && !table.has(dir) && !calendar.has(dir) && !isEntry(dir)
                },
              },
              { name: 'arco-calendar', priority: 30, test: dirTest(calendar) },
              { name: 'arco-table', priority: 20, test: dirTest(table) },
              { name: 'arco-entry', priority: 10, test: (id) => { const dir = arcoES.exec(id)?.[1]; return !!dir && isEntry(dir) } },
            ],
          },
        },
      },
    },
    server: {
      host,
      port,
      strictPort: true,
      proxy: {
        '/api/v1': {
          target: apiTarget,
          changeOrigin: true,
        },
      },
    },
    preview: {
      host,
      port,
      strictPort: true,
    },
  }
})
