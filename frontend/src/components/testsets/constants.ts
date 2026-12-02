// 测试集页共享的展示映射：判定标签、检查项名称、思考档位文案。
// 由表格与详情抽屉共用，避免两处各写一份导致文案漂移。

export const VERDICT_TAG: Record<string, { color: string; label: string }> = {
  pass: { color: "green", label: "通过" },
  partial: { color: "gold", label: "部分通过" },
  fail: { color: "red", label: "未通过" },
  error: { color: "default", label: "执行失败" },
};

export const CHECK_LABEL: Record<string, string> = {
  executed: "完成分析",
  keywords_all: "关键词（全部）",
  keywords_any: "关键词（任一）",
  expected_files: "期望文件",
  citation_pass: "引用校验",
  min_confidence: "置信度下限",
};

export const THINKING_LABEL: Record<string, string> = {
  off: "不思考", low: "快速", high: "标准", max: "深度",
};

