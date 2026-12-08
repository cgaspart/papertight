import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  build: { sourcemap: false },
  server: {
    host: '127.0.0.1',
    // The API is the FastAPI app. It must see the address the browser used (Host), not the proxy's target: it refuses
    // writes from a page served anywhere else, and another port on localhost counts as anywhere else.
    proxy: Object.fromEntries(['/api', '/gpu', '/admin', '/telemetry-browser.js'].map((path) => [path, {
      target: process.env.API_URL ?? 'http://127.0.0.1:8000',
      changeOrigin: false,
      configure: (proxy) => proxy.on('proxyReq', (proxyReq, req) => { if (req.headers.host) proxyReq.setHeader('host', req.headers.host) }),
    }])),
  },
})
