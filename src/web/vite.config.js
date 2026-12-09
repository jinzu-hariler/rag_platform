import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'VITE_')
  return {
  plugins: [vue()],
  base: '/',
  server: {
    port: 5173,
    proxy: {
      '/api': env.VITE_API_PROXY_TARGET || 'http://localhost:9663',
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
  }
})
