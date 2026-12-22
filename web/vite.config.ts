import { defineConfig } from 'vite'

// `npm run dev` proxies API calls to a running gateway. The control plane serves the production build.
export default defineConfig({
  esbuild: { jsx: 'automatic' },
  server: { proxy: { '/api': 'http://127.0.0.1:8731' } },
  build: { outDir: 'dist', emptyOutDir: true }
})
