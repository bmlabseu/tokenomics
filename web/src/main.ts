import { VueQueryPlugin } from '@tanstack/vue-query'
import { createPinia } from 'pinia'
import { createApp } from 'vue'

import App from './App.vue'
import './design/index.css'
import { router } from './router'

createApp(App)
  .use(createPinia())
  .use(VueQueryPlugin, {
    queryClientConfig: {
      defaultOptions: {
        queries: {
          staleTime: 30_000,
          refetchOnWindowFocus: false,
          // 401 and 404 are answers, not failures. Retrying a 404 for a tenant
          // the caller cannot see just delays the message.
          retry: (failureCount: number, error: unknown) => {
            const status = (error as { status?: number })?.status
            if (status && status < 500 && status !== 429) return false
            return failureCount < 2
          },
        },
      },
    },
  })
  .use(router)
  .mount('#app')
