// 进行中轮次的 SSE 流：把 delta 增量解析成结论、其余事件累积成过程时间线，
// 并处理断线重连。切会话/重试时由 resetForSwitch 清空流式残留。
import { useCallback, useEffect, useRef, useState } from "react";
import { message } from "antd";
import { Conversation, ProgressEvent, streamQuestionEvents } from "../api";
import { parseStreamAnswer, StreamAnswer } from "../streamAnswer";
import { emptyStreamAnswer } from "../components/chat/shared";

export function useChatStream(conv: Conversation | null, load: () => Promise<void>) {
  // 最后一轮的流式事件与结论（SSE 喂给对应 Turn 组件）
  const [liveEvents, setLiveEvents] = useState<ProgressEvent[]>([]);
  const [liveAnswer, setLiveAnswer] = useState<StreamAnswer>(emptyStreamAnswer());
  const streamQidRef = useRef<number | null>(null);
  const rawRef = useRef("");

  // 分析中轮次的实时累计 token（事件里带的最新值），头部汇总用它做增量
  const liveTokens = (() => {
    for (let i = liveEvents.length - 1; i >= 0; i -= 1) {
      const t = liveEvents[i]?.tokens;
      if (t) return t;
    }
    return 0;
  })();

  // 进行中的轮次：接入 SSE 流（含刷新/回访时任务仍在跑的场景）
  useEffect(() => {
    if (!conv) return;
    const running = (conv.questions || []).find(
      (q) => q.status === "queued" || q.status === "running",
    );
    if (!running || streamQidRef.current === running.id) return;
    streamQidRef.current = running.id;
    rawRef.current = "";
    setLiveEvents([]);
    setLiveAnswer(emptyStreamAnswer());
    const ctrl = new AbortController();
    let stopped = false;
    let retry = 0;

    const onEvent = (ev: ProgressEvent) => {
      if (ev.type === "end") {
        load(); // 终态：重拉会话，流式内容落为静态卡片
      } else if (ev.type === "delta") {
        rawRef.current += ev.text || "";
        setLiveAnswer(parseStreamAnswer(rawRef.current));
      } else {
        setLiveEvents((prev) => [...prev, ev]);
      }
    };

    // 断流重连：fetch 流不像 EventSource 会自动重连，不补这段的话
    // 网络闪断一次页面就永久停在「分析中」，只能手动刷新。
    // 最多 5 次、间隔递增；收到 end 或组件卸载后不再重连。
    const connect = async (): Promise<void> => {
      try {
        await streamQuestionEvents(running.id, onEvent, ctrl.signal);
      } catch {
        if (stopped || ctrl.signal.aborted) return;
        if (retry >= 5) {
          message.warning("实时进度连接中断，请刷新页面查看最新结果");
          return;
        }
        retry += 1;
        // 后端每次新 SSE 连接都从事件下标 0 全量重放（_event_stream 的 last=-1）。
        // 重连必须先清空本地累积，让重放的事件从头重建；否则断线前的 delta 会被
        // 再次 += 到 rawRef，把结论 JSON 拼成重复内容，过程时间线也会重复。
        rawRef.current = "";
        setLiveEvents([]);
        setLiveAnswer(emptyStreamAnswer());
        await new Promise((r) => setTimeout(r, Math.min(1000 * retry, 5000)));
        if (!stopped && !ctrl.signal.aborted) void connect();
      }
    };
    void connect();

    return () => {
      stopped = true;
      ctrl.abort();
      // StrictMode 下 effect 会挂载→清理→再挂载：清理时必须释放标记，
      // 否则第二次挂载会误判"已连接"而跳过重连，整页收不到任何 SSE 事件。
      if (streamQidRef.current === running.id) streamQidRef.current = null;
    };
  }, [conv, load]);

  const resetForSwitch = useCallback(() => {
    setLiveEvents([]);
    setLiveAnswer(emptyStreamAnswer());
    rawRef.current = "";
    streamQidRef.current = null;
  }, []);

  return { liveEvents, liveAnswer, liveTokens, resetForSwitch };
}
