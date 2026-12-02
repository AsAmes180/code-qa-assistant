// 测试环境初始化：jsdom 缺的浏览器 API 在这里补上，避免每个用例各写一遍。
import "@testing-library/jest-dom/vitest";
import { afterEach, vi } from "vitest";
import { cleanup } from "@testing-library/react";

// antd 的响应式栅格与 Tooltip 会读 matchMedia；jsdom 没有实现
if (!window.matchMedia) {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }),
  });
}

// 表格列宽拖拽（react-resizable）与 antd Table 观察尺寸时用到
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
if (!("ResizeObserver" in window)) {
  Object.defineProperty(window, "ResizeObserver", {
    writable: true,
    value: ResizeObserverStub,
  });
}

// 每个用例后卸载组件，避免 DOM 泄漏影响后续断言
afterEach(() => {
  cleanup();
});
