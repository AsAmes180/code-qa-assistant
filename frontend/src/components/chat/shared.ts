// 会话页共享常量与工具：档位映射、截图上限、节流窗口、空答案工厂、耗时格式化。
// 由聊天页与轮次组件共用，抽出来避免两处各写一份导致口径漂移。

import type { StreamAnswer } from "../../streamAnswer";

export const CONFIDENCE_TAGS: Record<string, { color: string; label: string }> = {
  high: { color: "green", label: "可信度：高" },
  medium: { color: "gold", label: "可信度：中" },
  low: { color: "orange", label: "可信度：低" },
};

// 单次提问最多附几张截图（与后端 MAX_PER_QUESTION 保持一致）
export const MAX_SHOTS = 3;

// 思考程度的短标签（输入框下拉用后端下发的完整文案，历史轮次用短标签）
// 档位与后端 THINKING_LEVELS 对应；auto/minimal/medium 仅用于展示历史数据
// （「自动」档已下线：它其实等价于「标准」，既不可预期也不省 token）
export const THINKING_SHORT: Record<string, string> = {
  off: "不思考", low: "快速", high: "标准", max: "深度",
  auto: "自动", minimal: "快速", medium: "标准",
};

// 新建会话的默认档位（与后端 DEFAULT_THINKING 一致，后端也会下发覆盖）
export const DEFAULT_THINKING = "low";

// 会话设置（模型/档位下拉）的合并窗口：窗口内的多次改动合成一次 PATCH。
// 取 500ms 是为了容下「改完档位马上去改模型」的正常手速，又短到不会让人觉得没保存
// （切会话、离开页面、发送消息前都会立即补发，不依赖这个窗口）。
export const SETTINGS_FLUSH_MS = 500;

// 前端侧档位白名单：路由 state 里带过来的值也校验一遍，非法值回默认
export const THINKING_VALUES = ["off", "low", "high", "max"];
export const normalizeThinking = (v?: string | null): string =>
  (v && THINKING_VALUES.includes(v) ? v : DEFAULT_THINKING);

export const emptyStreamAnswer = (): StreamAnswer => ({
  answerType: "", summary: "", reasons: [], codeLocations: [],
  conditions: "", uncertainties: [],
});

/** 耗时格式化（WorkBuddy 风格）：42s / 3m05s / 1h02m */
export function fmtDuration(start: string, end?: string | null): string {
  if (!start) return "";
  const from = new Date(start).getTime();
  const to = end ? new Date(end).getTime() : Date.now();
  const s = Math.max(0, Math.round((to - from) / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m${(s % 60).toString().padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h${(m % 60).toString().padStart(2, "0")}m`;
}

