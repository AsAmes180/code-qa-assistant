/**
 * 反馈条组件测试。
 *
 * 覆盖三类行为：
 * 1) 何时不渲染（测试轮次、未完成轮次）；
 * 2) 首次提交（good 一键提交 / partial 弹窗填原因与备注）；
 * 3) 已反馈状态的呈现与"修改反馈"回填。
 *
 * 接口层整体 mock 掉：这里验证的是交互与提交载荷，不是 HTTP。
 */
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import FeedbackBar from "../FeedbackBar";

const getFeedbackApi = vi.fn();
const setFeedbackApi = vi.fn();

vi.mock("../api", () => ({
  getFeedbackApi: (...args: unknown[]) => getFeedbackApi(...args),
  setFeedbackApi: (...args: unknown[]) => setFeedbackApi(...args),
}));

/** 造一个已完成、非测试来源的提问 */
function makeQuestion(over: Record<string, unknown> = {}) {
  return {
    id: 7,
    source: "normal",
    status: "done",
    content: "某按钮为什么置灰",
    ...over,
  } as never;
}

beforeEach(() => {
  getFeedbackApi.mockReset();
  setFeedbackApi.mockReset();
  getFeedbackApi.mockResolvedValue({ data: null });
  setFeedbackApi.mockResolvedValue({ data: { verdict: "good", reason_tags: [], comment: "" } });
});

describe("FeedbackBar 的显示条件", () => {
  it("测试集跑批生成的提问不显示反馈条", () => {
    const { container } = render(<FeedbackBar q={makeQuestion({ source: "test" })} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("未完成的分析轮不显示反馈条", () => {
    const { container } = render(<FeedbackBar q={makeQuestion({ status: "running" })} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("已完成的普通提问显示三个档位按钮", async () => {
    render(<FeedbackBar q={makeQuestion()} />);
    expect(await screen.findByRole("button", { name: /有帮助/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /部分正确/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /有误/ })).toBeInTheDocument();
  });

  it("进入时按 question id 拉取已有反馈", async () => {
    render(<FeedbackBar q={makeQuestion({ id: 42 })} />);
    await waitFor(() => expect(getFeedbackApi).toHaveBeenCalledWith(42));
  });

  it("拉取反馈失败不抛错、也不影响按钮可用（次要接口不应挡住结论）", async () => {
    getFeedbackApi.mockRejectedValue(new Error("500"));
    render(<FeedbackBar q={makeQuestion()} />);
    expect(await screen.findByRole("button", { name: /有帮助/ })).toBeInTheDocument();
  });
});

describe("提交反馈", () => {
  it("点击「有帮助」直接提交，且不携带原因标签", async () => {
    const user = userEvent.setup();
    render(<FeedbackBar q={makeQuestion()} />);
    await user.click(await screen.findByRole("button", { name: /有帮助/ }));
    await waitFor(() => expect(setFeedbackApi).toHaveBeenCalledTimes(1));
    const [id, payload] = setFeedbackApi.mock.calls[0];
    expect(id).toBe(7);
    expect(payload).toEqual({ verdict: "good", reason_tags: [], comment: "" });
  });

  it("点击「有误」打开弹窗，可直接提交（原因与备注都为空也允许）", async () => {
    const user = userEvent.setup();
    setFeedbackApi.mockResolvedValue({ data: { verdict: "bad", reason_tags: [], comment: "" } });
    render(<FeedbackBar q={makeQuestion()} />);
    await user.click(await screen.findByRole("button", { name: /有误/ }));
    // 弹窗出现后直接确认
    const confirm = await screen.findByRole("button", { name: /提交|确定/ });
    await user.click(confirm);
    await waitFor(() => expect(setFeedbackApi).toHaveBeenCalledTimes(1));
    expect(setFeedbackApi.mock.calls[0][1].verdict).toBe("bad");
  });

  it("提交成功后显示当前结论标签", async () => {
    const user = userEvent.setup();
    setFeedbackApi.mockResolvedValue({
      data: { verdict: "good", reason_tags: [], comment: "" },
    });
    render(<FeedbackBar q={makeQuestion()} />);
    await user.click(await screen.findByRole("button", { name: /有帮助/ }));
    expect(await screen.findByText("有帮助")).toBeInTheDocument();
  });

  it("提交失败时保留弹窗（不回滚用户已填内容）", async () => {
    const user = userEvent.setup();
    setFeedbackApi.mockRejectedValue(new Error("boom"));
    render(<FeedbackBar q={makeQuestion()} />);
    await user.click(await screen.findByRole("button", { name: /有误/ }));
    const confirm = await screen.findByRole("button", { name: /提交|确定/ });
    await user.click(confirm);
    // 弹窗仍在：原因输入框可见
    await waitFor(() => expect(setFeedbackApi).toHaveBeenCalled());
    expect(screen.queryByRole("dialog")).toBeInTheDocument();
  });
});

describe("已反馈状态", () => {
  it("已有反馈时展示结论标签与原因", async () => {
    getFeedbackApi.mockResolvedValue({
      data: { verdict: "partial", reason_tags: ["代码位置不对"], comment: "行号偏了一行" },
    });
    render(<FeedbackBar q={makeQuestion()} />);
    // 原因行只在「已反馈」视图渲染，先等它出现，避免抓到按钮态的「部分正确」按钮
    // （那个按钮会在数据到达后被卸载，直接断言会命中已脱离文档的旧节点）
    expect(await screen.findByText(/原因：.*代码位置不对/)).toBeInTheDocument();
    expect(screen.getAllByText("部分正确").length).toBeGreaterThan(0);
  });

  it("已有反馈时提供「修改反馈」入口", async () => {
    getFeedbackApi.mockResolvedValue({
      data: { verdict: "bad", reason_tags: ["答非所问"], comment: "" },
    });
    render(<FeedbackBar q={makeQuestion()} />);
    expect(await screen.findByRole("button", { name: /修改/ })).toBeInTheDocument();
  });
});
