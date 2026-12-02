// 会话轮次组件：已完成轮次的结论卡片（TurnAnswer）+ 单轮消息气泡（Turn）。
// 从聊天页抽出，仅依赖共享常量与展示组件，不含会话级状态。

import { useEffect, useRef, useState } from "react";
import {
  Alert, Avatar, Button, Card, Collapse, Spin, Space, Tag, Tooltip, Typography, message,
} from "antd";
import { CaretRightOutlined, RobotOutlined, UserOutlined } from "@ant-design/icons";
import { cancelQuestionApi, ProgressEvent, Question, retryQuestionApi } from "../../api";
import ProcessTimeline from "../../ProcessTimeline";
import FeedbackBar from "../../FeedbackBar";
import { ScreenshotList } from "../../Screenshots";
import { StreamAnswer } from "../../streamAnswer";
import StreamAnswerView, { CodeLocationsSection } from "../../StreamAnswerView";
import {
  CONFIDENCE_TAGS, emptyStreamAnswer, fmtDuration, THINKING_SHORT,
} from "./shared";

const { Text, Paragraph, Title } = Typography;

/** 已完成轮次的结构化结论卡片（聊天消息流内联渲染） */
// 已结束轮次的结论卡片：结论 / 原因 / 代码位置 / 待确认 + 置信度与引用校验标记。
// 与流式渲染（StreamAnswerView）保持同一套视觉，避免「分析中」和「分析完」长得不一样。
export function TurnAnswer({ q }: { q: Question }) {
  const a = q.answer;
  if (!a) return null;
  // 会话性回应（肯定/感谢等）：轻气泡即可，不套分析结论卡片
  if (a.answer_type === "chat") {
    return (
      <div style={{
        background: "#fafafa", border: "1px solid #f0f0f0", borderRadius: 12,
        borderTopLeftRadius: 2, padding: "10px 14px", fontSize: 14,
        lineHeight: 1.7, whiteSpace: "pre-wrap", maxWidth: "85%",
      }}>
        {a.summary}
      </div>
    );
  }
  const isQuestion = a.answer_type === "question";
  // confidence 不在白名单里时（后端新增档位 / 旧数据文案差异）显示中性标签，
  // 而不是把字段静默吞掉——否则用户以为「这一轮没有可信度」
  const conf = a.confidence
    ? (CONFIDENCE_TAGS[a.confidence] ?? {
        color: "default",
        label: `可信度：${a.confidence}`,
      })
    : null;
  return (
    <Card
      size="small"
      title={
        <Space size={8} wrap>
          <span>分析结论</span>
          {conf && <Tag color={conf.color}>{conf.label}</Tag>}
        </Space>
      }
    >
      <Paragraph style={{ fontSize: 15, marginBottom: 12, whiteSpace: "pre-wrap", lineHeight: 1.8 }}>
        {a.summary}
      </Paragraph>
      {a.reasons?.length > 0 && (
        <>
          <Title level={5} style={{ fontSize: 13, marginBottom: 8 }}>
            {isQuestion ? "要点说明" : "原因分析"}
          </Title>
          {a.reasons.map((r, i) => (
            <div key={i} style={{ fontSize: 13, lineHeight: 1.8, marginBottom: 6 }}>{i + 1}. {r}</div>
          ))}
        </>
      )}
      {a.conditions?.trim() && (
        <>
          <Title level={5} style={{ fontSize: 13, marginTop: 12, marginBottom: 8 }}>
            {isQuestion ? "补充说明" : "触发条件"}
          </Title>
          <Paragraph style={{ fontSize: 13, whiteSpace: "pre-wrap", lineHeight: 1.8 }}>
            {a.conditions}
          </Paragraph>
        </>
      )}
      {(a.code_locations?.length > 0 || a.uncertainties?.length > 0) && (
        <div style={{ marginTop: 10 }}>
          <CodeLocationsSection
            locations={a.code_locations || []}
            uncertainties={a.uncertainties || []}
          />
        </div>
      )}
    </Card>
  );
}

/** 会话内单个轮次：用户气泡（右） + 助手回答（左） */
// 单轮卡片：分析中显示实时时间线 + 流式结论，结束后切静态结论。
// live 表示「这一轮就是当前正在跑的那轮」，只有它接受 SSE 推送；
// 结束后自动折叠过程、展开结论（autoCollapsedRef 保证只自动折叠一次，不跟用户的手动操作打架）。
export function Turn({ q, live, liveEvents = [], liveAnswer, onRetried, onDeepen }: {
  q: Question;
  live: boolean;
  liveEvents?: ProgressEvent[];
  liveAnswer?: StreamAnswer;
  onRetried: () => void;
  /** 被轮数上限截断时的「继续深挖」入口（再跑一轮完整分析） */
  onDeepen?: () => void;
}) {
  const running = live && (q.status === "queued" || q.status === "running");

  /** 取消分析：排队中立即取消，运行中在下一轮边界停止（SSE 会推 end 事件） */
  const onCancel = async () => {
    try {
      const { data } = await cancelQuestionApi(q.id);
      message.info(data.message);
    } catch { /* 拦截器已提示 */ }
  };
  /** 重试失败的提问：重新入队后由父级重拉会话，SSE effect 会按新轮次自动重连 */
  const onRetry = async () => {
    try {
      await retryQuestionApi(q.id);
      message.success("已重新开始分析");
      onRetried();
    } catch { /* 拦截器已提示 */ }
  };
  // 分析中默认展开过程，完成后默认收起（WorkBuddy 式：点状态行展开回看）
  const [open, setOpen] = useState(running);
  const autoCollapsedRef = useRef(false);
  const [, tick] = useState(0);
  // 进行中轮次用父级 SSE 喂入的事件；历史轮次展示持久化的过程快照
  const events = running
    ? liveEvents
    : (q.progress && q.progress.length > 0 ? q.progress : []);
  const streamAnswer = running ? liveAnswer ?? emptyStreamAnswer() : emptyStreamAnswer();

  const hasStream = Boolean(
    streamAnswer.summary || streamAnswer.reasons.length ||
    streamAnswer.codeLocations.length || streamAnswer.conditions ||
    streamAnswer.uncertainties.length,
  );

  // 结论首字出现时自动收起过程面板（只触发一次）
  useEffect(() => {
    if (running && hasStream && !autoCollapsedRef.current) {
      autoCollapsedRef.current = true;
      setOpen(false);
    }
  }, [running, hasStream]);

  // 分析中每秒刷新耗时
  useEffect(() => {
    if (!running) return;
    const t = setInterval(() => tick((x) => x + 1), 1000);
    return () => clearInterval(t);
  }, [running]);

  const rounds = events.filter((e) => e.type === "round").length || q.rounds_used || 0;
  // 实时 token：过程事件里带累计值（每轮模型返回后更新）；完成后用落库的最终值兜底
  const liveTokens = (() => {
    for (let i = events.length - 1; i >= 0; i -= 1) {
      const t = events[i].tokens;
      if (t) return t;
    }
    return 0;
  })();
  const shownTokens = q.tokens_used || liveTokens;
  const duration = fmtDuration(q.created_at, running ? null : q.finished_at);
  const toggleable = events.length > 0 || running;

  return (
    <div style={{ marginBottom: 28 }}>
      {/* 用户提问气泡：靠右，带头像 */}
      <div style={{ display: "flex", justifyContent: "flex-end", gap: 10, marginBottom: 12 }}>
        <div style={{
          maxWidth: "78%", background: "#e6f4ff", border: "1px solid #91caff",
          borderRadius: 12, borderTopRightRadius: 2, padding: "10px 14px",
          whiteSpace: "pre-wrap", fontSize: 14, lineHeight: 1.7,
        }}>
          {q.content || <Text type="secondary">（仅截图提问）</Text>}
          <ScreenshotList items={q.attachments} />
        </div>
        <Avatar style={{ background: "#1677ff", flexShrink: 0 }} icon={<UserOutlined />} />
      </div>
      {/* 助手侧：头像 + 状态行 + 过程 + 结论 */}
      <div style={{ display: "flex", justifyContent: "flex-start", gap: 10 }}>
        <Avatar style={{ background: "#5b8ff0", flexShrink: 0 }} icon={<RobotOutlined />} />
        <div style={{ width: "100%", maxWidth: "88%", minWidth: 0 }}>
          {/* WorkBuddy 式状态行：已完成 Xm Ys ›，点击展开/收起分析过程 */}
          <div
            onClick={() => toggleable && setOpen((o) => !o)}
            style={{
              display: "inline-flex", alignItems: "center", gap: 6,
              marginBottom: open ? 4 : 8, fontSize: 13,
              cursor: toggleable ? "pointer" : "default",
              color: q.status === "failed" ? "#cf1322" : "#8c8c8c",
              userSelect: "none",
            }}
            title={toggleable ? "点击查看分析过程" : undefined}
          >
            {running ? (
              <>
                分析中 {duration} <Spin size="small" style={{ marginRight: 2 }} />
                {shownTokens > 0 && (
                  <Tooltip
                    title={q.prompt_tokens
                      ? `输入 ${q.prompt_tokens.toLocaleString()} · 输出 ${(q.completion_tokens ?? 0).toLocaleString()}`
                      : undefined}
                  >
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      · {shownTokens.toLocaleString()} Token
                    </Text>
                  </Tooltip>
                )}
                <Button
                  size="small" type="link" style={{ padding: 0, height: "auto", fontSize: 12 }}
                  onClick={(e) => { e.stopPropagation(); onCancel(); }}
                >
                  取消
                </Button>
              </>
            ) : q.status === "failed" ? (
              <>分析失败</>
            ) : (
              <>已完成 {duration}</>
            )}
            {/* 本轮用了哪个模型 / 思考程度（留痕回溯，管理员改过配置也能对得上） */}
            {q.model_name && (
              <Tooltip
                title={`本轮模型：${q.model_name} · 思考程度：${THINKING_SHORT[q.thinking || "auto"] || "自动"}`}
              >
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {q.model_name} / {THINKING_SHORT[q.thinking || "auto"] || "自动"}
                </Text>
              </Tooltip>
            )}
            {toggleable && (
              <CaretRightOutlined
                style={{ fontSize: 11, transition: "transform 0.2s", transform: open ? "rotate(90deg)" : "none" }}
              />
            )}
          </div>

          {events.length > 0 && (
            <Collapse
              size="small"
              activeKey={open ? ["p"] : []}
              onChange={(k) => setOpen(k.length > 0)}
              style={{ marginBottom: 8, background: "#fafafa" }}
              items={[{
                key: "p",
                label: (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    分析过程（{rounds} 轮检索{shownTokens ? ` · ${shownTokens.toLocaleString()} Token` : ""}）
                  </Text>
                ),
                children: <ProcessTimeline events={events} />,
              }]}
            />
          )}

          {q.status === "failed" && (
            <Alert
              type="error" showIcon message="本轮分析失败"
              description={q.error || "未知错误"}
              action={
                <Space size={8}>
                  <Button size="small" type="primary" onClick={onRetry}>重试本轮</Button>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    或直接重新发送这个问题
                  </Text>
                </Space>
              }
            />
          )}

          {running && hasStream && <StreamAnswerView answer={streamAnswer} />}

          {q.status === "done" && <TurnAnswer q={q} />}

          {/* 反馈条：bad case 用户标注入口（已完成分析的轮次才显示） */}
          {q.status === "done" && <FeedbackBar q={q} />}

          {/* 轮数用尽提示：结论可能是被「轮数上限」截断的，而不是真的查完了。
              给一个显式入口再跑一轮（新的一轮有独立的轮数预算），
              比让模型在单轮里无限兜圈便宜得多。 */}
          {q.status === "done" && onDeepen && (q.round_limit ?? 0) > 0
            && q.rounds_used >= (q.round_limit ?? 0) && (
            <div style={{ marginTop: 8 }}>
              <Space size={8} wrap>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  已达本轮检索上限（{q.rounds_used}/{q.round_limit} 轮），结论可能未完全展开
                </Text>
                <Button size="small" onClick={onDeepen}>继续深挖</Button>
              </Space>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

export default Turn;
