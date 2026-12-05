import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

// https://vite.dev/config/
export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src')
    }
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true
      },
      // 分享页 og 壳（部署由 nginx 代理，开发时同样转给后端，链接才不会 404）
      '/share': {
        target: 'http://localhost:8000',
        changeOrigin: true
      }
    }
  }
})

