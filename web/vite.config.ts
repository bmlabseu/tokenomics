import { fileURLToPath, URL } from 'node:url'

import tailwindcss from '@tailwindcss/vite'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

// The dev server proxies /api and /accounts to Django so the SPA runs on the
// same origin it does in production -- session cookie and CSRF behave
// identically, and CORS never enters the picture.
const API_TARGET = process.env.VITE_API_TARGET ?? 'http://localhost:8000'

export default defineConfig({
  plugins: [vue(), tailwindcss()],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: API_TARGET, changeOrigin: false },
      '/accounts': { target: API_TARGET, changeOrigin: false },
      // Django serves /static (demo avatars, admin assets); nginx proxies it in
      // the stack, so the dev server has to as well or every image 404s to HTML.
      '/static': { target: API_TARGET, changeOrigin: false },
    },
  },
  build: {
    // Sourcemaps ship: this is an AGPL product and the bundle is inspectable
    // anyway, so hiding the mapping only costs us bug reports.
    sourcemap: true,
    rollupOptions: {
      output: {
        // Vite 8's default bundler (Rolldown) only accepts a function here --
        // the Rollup-era `{ chunkName: [specifiers] }` object form throws
        // "manualChunks is not a function" at build time, not lint time, so
        // this only ever surfaced once the build actually ran under Rolldown.
        // Matching on the *resolved* id, not the import specifier: every
        // echarts submodule resolves under `echarts/lib/...`
        // (`echarts/core`/`echarts/charts` are only the specifiers this repo
        // imports by, never a substring of the file that ends up on disk),
        // so matching the old specifier strings silently split nothing and
        // left the whole library inlined into whichever view imported it
        // first -- this is the fix, not just the function-vs-object port.
        manualChunks(id) {
          if (id.includes('node_modules/echarts/') || id.includes('node_modules/zrender/')) {
            return 'echarts'
          }
        },
      },
    },
  },
  test: {
    environment: 'happy-dom',
    globals: true,
    include: ['src/**/*.spec.ts'],
    setupFiles: ['./src/test/setup.ts'],
  },
})
