import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

// 开发时：npm run dev（5173），/api 代理到本机的 python 服务（8000）
// 上线时：npm run build → dist/，由 FastAPI 直接托管，不需要 node 常驻
export default defineConfig({
  plugins: [vue()],
  base: "/",
  build: {
    outDir: "dist",
    emptyOutDir: true,
    chunkSizeWarningLimit: 900,
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        // SSE 不能被缓冲，否则流式步骤会一次性全吐出来
        configure: (proxy) => {
          proxy.on("proxyRes", (proxyRes) => {
            proxyRes.headers["cache-control"] = "no-cache";
          });
        },
      },
    },
  },
});
