// 跑批详情抽屉：逐用例结果 + 检查明细 + 答案摘要，执行中轮询进度。
import { useEffect, useState } from "react";
import { Button, Drawer, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import {
  TestRunData, TestRunItemData, cancelTestRunApi, testRunApi,
} from "../../api";
import { CHECK_LABEL, THINKING_LABEL, VERDICT_TAG } from "./constants";

const { Text } = Typography;

/** 跑批详情抽屉：逐用例结果 + 检查明细 + 答案摘要 */
export function RunDrawer(props: {
  runId: number | null;
  onClose: () => void;
}) {
  const [run, setRun] = useState<TestRunData | null>(null);
  useEffect(() => {
    if (!props.runId) return;
    setRun(null);
    let alive = true;
    const load = async () => {
      try {
        const { data } = await testRunApi(props.runId!);
        if (alive) setRun(data);
        // 执行中每 5s 轮询一次进度（跑批无 SSE，轮询即可）
        if (data.status === "running" && alive) {
          setTimeout(load, 5000);
        }
      } catch { /* 关闭后忽略 */ }
    };
    load();
    return () => {
      alive = false;
    };
  }, [props.runId]);

  const onCancel = async () => {
    if (!props.runId) return;
    try {
      const { data } = await cancelTestRunApi(props.runId);
      message.info(data.message);
    } catch { /* 拦截器已提示 */ }
  };

  return (
    <Drawer
      open={props.runId !== null}
      onClose={props.onClose}
      width={860}
      title={
        run ? (
          <Space size={8} wrap>
            <span>跑批 #{run.id} · {run.project_name} / {run.branch}</span>
            {run.status === "running" && (
              <Button size="small" danger onClick={onCancel}>取消跑批</Button>
            )}
          </Space>
        ) : "跑批详情"
      }
    >
      {!run ? (
        <Text type="secondary">加载中…</Text>
      ) : (
        <>
          <Space size={16} wrap style={{ marginBottom: 12 }}>
            <Tag color={run.status === "done" ? "green" : run.status === "failed" ? "red" : "blue"}>
              {run.status === "done" ? "已完成" : run.status === "failed" ? "失败" : "执行中"}
            </Tag>
            <Text>{run.model_name || "默认模型"} / {THINKING_LABEL[run.thinking] || run.thinking}</Text>
            <Text type="secondary">
              通过 {run.passed} · 部分 {run.partial} · 未过/失败 {run.failed} · 共 {run.total}
              {run.status === "running" && `（已完成 ${run.finished}）`}
            </Text>
            <Text type="secondary">{run.tokens_used.toLocaleString()} Token</Text>
            {run.base_commit && (
              <Tooltip
                title={run.index_match
                  ? `语义索引与跑批 commit 一致（@${run.index_commit || "无"}）`
                  : `语义索引（@${run.index_commit || "无"}）与跑批 commit（@${run.base_commit.slice(0, 12)}）不一致——跑批执行时索引可能过期，检索会静默降级`}
              >
                <Tag color={run.index_match === false ? "orange" : "default"}>
                  代码 @{run.base_commit.slice(0, 8)} · 索引 @{run.index_commit ? run.index_commit.slice(0, 8) : "无"}
                </Tag>
              </Tooltip>
            )}
            {run.error && <Tag color="orange">{run.error}</Tag>}
          </Space>
          <Table
            rowKey="id" size="small"
            dataSource={run.items || []}
            pagination={false}
            expandable={{
              expandedRowRender: (r: TestRunItemData) => (
                <div style={{ padding: "4px 0" }}>
                  <div style={{ marginBottom: 6 }}>
                    <Text strong style={{ fontSize: 13 }}>期望与检查：</Text>
                  </div>
                  {(r.checks || []).map((c, i) => (
                    <div key={i} style={{ fontSize: 12, marginBottom: 2 }}>
                      {c.passed ? "✓" : "✗"} {CHECK_LABEL[c.name] || c.name}
                      {c.detail && (
                        <Text type="secondary" style={{ marginLeft: 8 }}>{c.detail}</Text>
                      )}
                    </div>
                  ))}
                  {r.answer_summary && (
                    <div style={{ marginTop: 8, fontSize: 12 }}>
                      <Text strong>本次结论摘要：</Text>
                      <div style={{ whiteSpace: "pre-wrap", color: "#555" }}>
                        {r.answer_summary}
                      </div>
                    </div>
                  )}
                  {r.cited_files.length > 0 && (
                    <div style={{ marginTop: 6, fontSize: 12 }}>
                      <Text strong>引用文件：</Text>
                      <Space size={4} wrap style={{ marginTop: 4 }}>
                        {r.cited_files.map((f) => <Tag key={f} style={{ fontSize: 11 }}>{f}</Tag>)}
                      </Space>
                    </div>
                  )}
                  {r.error && (
                    <div style={{ marginTop: 6, color: "#cf1322", fontSize: 12 }}>{r.error}</div>
                  )}
                </div>
              ),
            }}
            columns={[
              { title: "用例", dataIndex: "case_title", ellipsis: true,
                render: (v, r) => v || r.case_content.slice(0, 40) },
              {
                title: "结果", dataIndex: "verdict", width: 100,
                render: (v) => (v ? <Tag color={VERDICT_TAG[v]?.color}>{VERDICT_TAG[v]?.label}</Tag> : "待执行"),
              },
              {
                title: "检查", width: 110,
                render: (_, r) => {
                  const total = (r.checks || []).filter((c) => c.name !== "executed").length;
                  const ok = (r.checks || []).filter((c) => c.passed && c.name !== "executed").length;
                  return total ? `${ok}/${total}` : "—";
                },
              },
              { title: "Token", dataIndex: "tokens_used", width: 90,
                render: (v) => (v || v === 0 ? v.toLocaleString() : "—") },
              { title: "用时", dataIndex: "duration_seconds", width: 80,
                render: (v) => (v ? `${v}s` : "—") },
              { title: "提问轮", dataIndex: "question_id", width: 80,
                render: (v) => (v ? `#${v}` : "—") },
            ]}
          />
        </>
      )}
    </Drawer>
  );
}


export default RunDrawer;
