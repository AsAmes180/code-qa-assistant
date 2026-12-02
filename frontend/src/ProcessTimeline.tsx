// 分析过程时间线：把 SSE 推送的进度事件渲染成「第 N 轮 → 调了哪些工具 → 结果如何」。
//
// 事件类型与渲染的对应（与后端 questions.py 的事件结构一一对应）：
//   round  一轮开始：模型思路 commentary + 计划工具 + 累计 token
//   tool   工具执行完：名称 + 参数摘要 brief + 结果摘要 summary
//   info   提示信息（模型选择、截图、格式重试…）
// 历史轮次回看时用的是存在 questions.progress_json 里的快照，结构相同。

import { Timeline, Typography } from "antd";
import type { ProgressEvent } from "./api";

const { Text } = Typography;

const TOOL_LABELS: Record<string, string> = {
  search_code: "搜索代码",
  read_file: "读取文件",
  list_files: "查看目录",
};

export const toolLabel = (name?: string) => TOOL_LABELS[name || ""] || name || "工具";
export const toolDesc = (t: { name: string; brief?: string }) =>
  t.brief ? `${toolLabel(t.name)}（${t.brief}）` : toolLabel(t.name);

export const timelineItems = (events: ProgressEvent[]) =>
  events.map((ev) => {
    if (ev.type === "round") {
      return {
        color: "blue",
        children: (
          <div>
            <Text strong>第 {ev.round} 轮</Text>
            {/* 该轮模型返回后的累计 token：分析过程中就能看到数字往上涨 */}
            {ev.tokens ? (
              <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
                累计 {ev.tokens.toLocaleString()} Token
              </Text>
            ) : null}
            {(ev.tools || []).length > 0 && (
              <div>
                <Text type="secondary">
                  调用工具：{(ev.tools || []).map(toolDesc).join("、")}
                </Text>
              </div>
            )}
            {ev.commentary && (
              <div style={{ marginTop: 2 }}>
                <Text>{ev.commentary}</Text>
              </div>
            )}
          </div>
        ),
      };
    }
    if (ev.type === "tool") {
      return {
        color: "gray",
        children: (
          <Text type="secondary">
            {toolDesc({ name: ev.name || "", brief: ev.brief })}
            {ev.summary ? ` → ${ev.summary}` : ""}
          </Text>
        ),
      };
    }
    return {
      color: "gray",
      children: <Text type="secondary">{ev.text || ""}</Text>,
    };
  });

/** 分析过程时间线（问答详情页与会话聊天页共用） */
export default function ProcessTimeline({ events }: { events: ProgressEvent[] }) {
  return <Timeline items={timelineItems(events)} style={{ marginBottom: 0 }} />;
}
