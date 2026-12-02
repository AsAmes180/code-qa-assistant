// 结论展示组件：把 StreamAnswer 渲染成「结论 + 原因 + 代码位置 + 待确认」。
//
// 两种用法共用同一套渲染：
// - 分析进行中：传入流式解析的 partial 结果，未完成的代码块显示「生成中」；
// - 分析结束：传入落库的完整 answer（结构一致，且带 verified 引用校验标记）。
// 设计上让「流式」与「历史回看」长得一样，用户不会觉得两个界面是两套东西。

import React from "react";
import { Card, Collapse, List, Space, Spin, Tag, Typography } from "antd";
import type { StreamAnswer, StreamCodeLocation } from "./streamAnswer";

const { Text, Title, Paragraph } = Typography;

export const CODE_STYLE: React.CSSProperties = {
  background: "#f6f8fa", padding: 12, borderRadius: 6,
  fontSize: 12, overflow: "auto", maxHeight: 360,
};

/** 代码位置标题：文件:起始行-结束行 */
export const locFilePath = (loc: {
  file: string; line_start?: number; line_end?: number;
}) => {
  if (!loc.file) return "（正在生成…）";
  if (!loc.line_start) return loc.file;
  const range =
    loc.line_end && loc.line_end !== loc.line_start
      ? `${loc.line_start}-${loc.line_end}`
      : `${loc.line_start}`;
  return `${loc.file}:${range}`;
};

/** 引用校验标注（幻觉治理）：true=已核实 / false=未核实；流式生成中无此字段 */
const VerifyTag = ({ loc }: { loc: StreamCodeLocation }) => {
  if (loc.verified === undefined || loc.verified === null) return null;
  return loc.verified ? (
    <Tag color="green">已核实</Tag>
  ) : (
    <Tag color="orange">未核实</Tag>
  );
};

/** 单个代码位置卡片（流式与最终结果共用） */
export const CodeLocationCard = ({ loc }: { loc: StreamCodeLocation }) => (
  <Card
    type="inner" size="small"
    title={
      <Space size={8} wrap>
        <Text code>{locFilePath(loc)}</Text>
        <VerifyTag loc={loc} />
      </Space>
    }
    style={{ marginBottom: 12 }}
  >
    {loc.explanation && <Paragraph type="secondary">{loc.explanation}</Paragraph>}
    {loc.snippet && <pre style={CODE_STYLE}>{loc.snippet}</pre>}
    {loc.partial && <Text type="secondary"> ▍</Text>}
  </Card>
);

/**
 * 代码位置 + 待确认项 折叠区（默认收起）：结论优先展示，用户需要核对代码 /
 * 截图给研发时再主动展开查看。待确认项（建议与研发确认的内容）并入同一折叠区。
 */
export function CodeLocationsSection({
  locations, uncertainties = [],
}: {
  locations: StreamCodeLocation[];
  uncertainties?: string[];
}) {
  const verified = locations.filter((l) => l.verified === true).length;
  if (!locations.length && !uncertainties.length) return null;
  return (
    <Collapse
      size="small"
      ghost
      style={{ marginTop: 4 }}
      items={[{
        key: "locs",
        label: (
          <Space size={8} wrap>
            {locations.length > 0 && (
              <Text strong style={{ fontSize: 13 }}>
                代码位置（{locations.length} 处）
              </Text>
            )}
            {verified > 0 && (
              <Tag color={verified === locations.length ? "green" : "orange"}>
                引用校验 {verified}/{locations.length} 通过
              </Tag>
            )}
            {uncertainties.length > 0 && (
              <Tag color="gold">待确认项（{uncertainties.length} 条）</Tag>
            )}
            <Text type="secondary" style={{ fontSize: 12 }}>
              {uncertainties.length > 0 ? "点击展开查看代码与待确认项" : "点击展开查看代码"}
            </Text>
          </Space>
        ),
        children: (
          <>
            {locations.map((loc, i) => <CodeLocationCard key={i} loc={loc} />)}
            {uncertainties.length > 0 && (
              <div style={{
                background: "#fffbe6", border: "1px solid #ffe58f",
                borderRadius: 6, padding: "10px 14px",
              }}>
                <Text strong style={{ color: "#ad6800", display: "block", marginBottom: 6 }}>
                  ⚠ 以下内容建议与研发确认
                </Text>
                <ul style={{ margin: 0, paddingLeft: 18, color: "#ad6800", fontSize: 13, lineHeight: 1.8 }}>
                  {uncertainties.map((u, i) => <li key={i}>{u}</li>)}
                </ul>
              </div>
            )}
          </>
        ),
      }]}
    />
  );
}

/**
 * 结论流式生成中的卡片：正文、要点、代码位置、补充说明、确认项按到达顺序逐步累积。
 * 内容随解析结果变化，未到达的部分不渲染。
 */
export default function StreamAnswerView({ answer }: { answer: StreamAnswer }) {
  const isQuestion = answer.answerType === "question";
  const lastSectionArrived =
    !answer.codeLocations.length && !answer.conditions;

  return (
    <Card
      title={<Space size={8}><Spin size="small" /><span>结论（生成中…）</span></Space>}
      style={{ marginTop: 16 }}
    >
      {answer.summary && (
        <Paragraph style={{ fontSize: 15, whiteSpace: "pre-wrap", marginBottom: 12, lineHeight: 1.8 }}>
          {answer.summary}
          {lastSectionArrived && !answer.reasons.length && (
            <Text type="secondary"> ▍</Text>
          )}
        </Paragraph>
      )}

      {answer.reasons.length > 0 && (
        <>
          <Title level={5} style={{ marginBottom: 6 }}>
            {isQuestion ? "要点说明" : "原因分析"}
          </Title>
          <List
            size="small" dataSource={answer.reasons}
            renderItem={(item, i) => (
              <List.Item style={{ padding: "6px 0" }}>
                <Text style={{ lineHeight: 1.7 }}>{i + 1}. {item}</Text>
              </List.Item>
            )}
          />
        </>
      )}

      <CodeLocationsSection
        locations={answer.codeLocations}
        uncertainties={answer.uncertainties}
      />

      {answer.conditions && (
        <>
          <Title level={5} style={{ marginTop: 12, marginBottom: 6 }}>
            {isQuestion ? "补充说明" : "触发条件"}
          </Title>
          <Paragraph style={{ whiteSpace: "pre-wrap", marginBottom: 4 }}>{answer.conditions}</Paragraph>
        </>
      )}
    </Card>
  );
}
