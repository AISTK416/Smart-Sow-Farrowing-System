import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// host 默认 0.0.0.0，方便同网段其他机器（手机/同事电脑）访问
// 需要只允许本机时：HOST=127.0.0.1 npm run dev
//
// /api 反向代理到本机的 pigapi（server/pigapi.py），这样在开发模式下
// 前端可以直接用同源路径 /api/xxx，不用操心跨域和浏览器代理设置。
const API_TARGET = process.env.API_TARGET || 'http://127.0.0.1:8081'

export default defineConfig({
  plugins: [vue()],
  server: {
    host: process.env.HOST || '0.0.0.0',
    port: Number(process.env.PORT) || 5273,
    proxy: {
      '/api': { target: API_TARGET, changeOrigin: true }
    }
  },
  preview: {
    host: process.env.HOST || '0.0.0.0',
    port: Number(process.env.PORT) || 5273,
    proxy: {
      '/api': { target: API_TARGET, changeOrigin: true }
    }
  },
  build: {
    // 三方库单独成块：升级业务代码时浏览器还能命中旧缓存，手机上二次打开更快
    rollupOptions: {
      output: {
        manualChunks: {
          vue: ['vue', 'vue-router'],
          element: ['element-plus', '@element-plus/icons-vue'],
          echarts: ['echarts/core', 'echarts/charts', 'echarts/components', 'echarts/renderers']
        }
      }
    }
  }
})
