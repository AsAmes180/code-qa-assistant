import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

// 单测与构建配置分开：构建走 vite.config.ts，测试走这里，互不干扰。
export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    // 两种后缀分开写：glob 的 {ts,tsx} 展开在部分版本下不生效，会静默漏掉 tsx 用例
    include: ["src/**/*.test.ts", "src/**/*.test.tsx"],
    // antd 的样式与 echarts 在 jsdom 下无意义，跳过 CSS 处理
    css: false,
    restoreMocks: true,
    // 多个 worker 并行时会同时写同一份模块转换缓存，在部分系统上触发 EPERM。
    // 测试文件数量不多，串行执行的耗时代价可忽略，换来稳定无告警的运行结果。
    fileParallelism: false,
  },
});
