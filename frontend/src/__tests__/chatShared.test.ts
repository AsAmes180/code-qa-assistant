/**
 * 会话页共享工具的单元测试：耗时格式化与思考档位白名单。
 * 这两个函数从聊天页抽出到 components/chat/shared.ts，被主组件与 Turn 组件共用，
 * 格式化/校验一旦漂移，整页的耗时显示与档位选择都会出错，值得单独锁定。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { fmtDuration, normalizeThinking } from "../components/chat/shared";

describe("fmtDuration", () => {
  afterEach(() => vi.useRealTimers());

  it("无起始时间返回空串（未开始时不要显示 0s）", () => {
    expect(fmtDuration("")).toBe("");
  });

  it("不足一分钟显示秒", () => {
    const start = "2026-01-01T00:00:00Z";
    expect(fmtDuration(start, "2026-01-01T00:00:42Z")).toBe("42s");
  });

  it("整分钟补零显示秒", () => {
    const start = "2026-01-01T00:00:00Z";
    expect(fmtDuration(start, "2026-01-01T00:03:05Z")).toBe("3m05s");
  });

  it("上小时显示时与分", () => {
    const start = "2026-01-01T00:00:00Z";
    expect(fmtDuration(start, "2026-01-01T01:02:00Z")).toBe("1h02m");
  });

  it("结束时间早于开始时间时钳到 0，不出现负数", () => {
    const start = "2026-01-01T00:00:00Z";
    expect(fmtDuration(start, "2025-12-31T23:59:00Z")).toBe("0s");
  });

  it("不传结束时间时用当前时间，并向上取到秒", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:10Z"));
    expect(fmtDuration("2026-01-01T00:00:00Z")).toBe("10s");
  });
});

describe("normalizeThinking", () => {
  it("后端白名单内的档位原样保留", () => {
    for (const v of ["off", "low", "high", "max"]) {
      expect(normalizeThinking(v)).toBe(v);
    }
  });

  it("已下线的历史档位回落到默认「快速」", () => {
    // auto/minimal/medium 只用于展示历史数据，不作为合法输入
    expect(normalizeThinking("auto")).toBe("low");
    expect(normalizeThinking("minimal")).toBe("low");
    expect(normalizeThinking("medium")).toBe("low");
  });

  it("空值与非法值回落到默认", () => {
    expect(normalizeThinking()).toBe("low");
    expect(normalizeThinking(null)).toBe("low");
    expect(normalizeThinking("")).toBe("low");
    expect(normalizeThinking("ultra")).toBe("low");
  });
});

describe("共享档位/截图映射", () => {
  it("THINKING_SHORT 覆盖全部合法档位与历史档位", async () => {
    const { THINKING_SHORT } = await import("../components/chat/shared");
    for (const v of ["off", "low", "high", "max", "auto", "minimal", "medium"]) {
      expect(THINKING_SHORT[v]).toBeTruthy();
    }
  });

  it("MAX_SHOTS 与后端上限一致", async () => {
    const { MAX_SHOTS } = await import("../components/chat/shared");
    expect(MAX_SHOTS).toBe(3);
  });
});
