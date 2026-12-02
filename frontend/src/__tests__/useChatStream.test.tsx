/**
 * SSE 流式 hook 的回归测试：重点是断线重连时的本地累积清理。
 *
 * 后端每次新 SSE 连接都从事件下标 0 全量重放（questions._event_stream 的 last=-1），
 * 所以前端重连时必须清空 rawRef 再从头接收；否则断线前的 delta 会被重复 += 到
 * 累积文本上，把结论 JSON 拼成无法解析的内容。这里用两次不同值的 summary 来
 * 精确区分「清空后重建」与「重复累加」——若未清空，首轮的值会残留在结果里。
 */
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation, ProgressEvent } from "../api";

const streamMock = vi.fn();

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, streamQuestionEvents: (...args: unknown[]) => streamMock(...args) };
});

import { useChatStream } from "../hooks/useChatStream";

function runningConv(): Conversation {
  return {
    id: 7,
    questions: [{ id: 42, status: "running" }],
  } as unknown as Conversation;
}

describe("useChatStream 断线重连", () => {
  beforeEach(() => {
    streamMock.mockReset();
  });

  it("重连时清空上一轮的 delta 累积，用重放事件从头重建结论", async () => {
    let call = 0;
    streamMock.mockImplementation(
      async (_id: number, onEvent: (ev: ProgressEvent) => void) => {
        call += 1;
        if (call === 1) {
          // 首次连接：推入半截 JSON 后断线
          onEvent({ type: "delta", text: '{"summary":"第一轮"' });
          throw new Error("连接中断");
        }
        // 重连：后端从下标 0 全量重放，推入完整 JSON
        onEvent({ type: "delta", text: '{"summary":"第二轮"}' });
      },
    );

    // conv / load 必须是稳定引用：hook 的 effect 依赖 [conv, load]，
    // 若每次渲染都新建对象会导致 effect 反复重连（测试里表现为无限循环）。
    const conv = runningConv();
    const load = vi.fn(async () => undefined);
    const { result } = renderHook(() => useChatStream(conv, load));

    await waitFor(() => expect(streamMock).toHaveBeenCalledTimes(2), { timeout: 5000 });
    await waitFor(() => expect(result.current.liveAnswer.summary).toBe("第二轮"));

    // 若重连未清空 rawRef，累积文本会是「第一轮」+「第二轮」的拼接，
    // 正则会取到首轮残留的「第一轮」——这里断言最终是重放值，证明清理生效。
    expect(result.current.liveAnswer.summary).not.toContain("第一轮");
    expect(result.current.liveEvents).toEqual([]);
  });
});
