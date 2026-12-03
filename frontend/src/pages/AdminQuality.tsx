// 质量报表页：完成率、引用校验通过率、置信度分布、一轮解决率、Token 趋势 + 坏例清单。
//
// 两个页签：
// - 报表：聚合数字（口径说明写在页面下方，改动统计逻辑时记得同步改文案）；
// - 坏例清单：bad case 三类信号（用户标注 / 引用校验疑似 / 分析失败），
//   每条可一键转为测试用例（进 AdminTestSets 回归）。
//
// 口径说明写在页面下方（指标口径那块文案），改动统计逻辑时记得同步改文案，
// 否则面试/评审时会出现「页面数字与解释对不上」。

import { useCallback, useEffect, useState } from "react";
import {
  Button, Card, Col, Form, Input, Modal, Progress, Row, Segmented,
  Select, Space, Statistic, Table, Tabs, Tag, Tooltip, Typography, message,
} from "antd";
import {
  BadcaseItem, Paged, QualitySummary, badcasesApi, convertBadcaseApi,
  qualitySummaryApi, triageBadcaseApi,
} from "../api";
import ResizableTable from "../ResizableTable";

const { Text } = Typography;

// 坏例处置状态机与归因枚举（与后端 BADCASE_STATUSES / BADCASE_CAUSES 一致）
const BC_STATUS: Record<string, { label: string; color: string }> = {
  open: { label: "待处理", color: "orange" },
  triaged: { label: "已归因", color: "blue" },
  converted: { label: "已转用例", color: "purple" },
  ignored: { label: "已忽略", color: "default" },
};
const BC_CAUSE: Record<string, string> = {
  index_stale: "索引过期",
  retrieval_miss: "检索未命中",
  generation_error: "生成错误",
  context_trim: "上下文裁剪",
  other: "其他",
};

const CONF_COLOR: Record<string, string> = {
  high: "success", medium: "warning", low: "error",
};
const CONF_TEXT: Record<string, string> = {
  high: "高（有代码直接佐证）", medium: "中（有推断成分）", low: "低（部分核实）",
};

function pct(v: number | null | undefined): string {
  return v === null || v === undefined ? "—" : `${(v * 100).toFixed(1)}%`;
}

/** 质量报表（管理端）：完成率、引用校验通过率、置信度、追问解决率、趋势 */
function ReportView() {
  const [data, setData] = useState<QualitySummary | null>(null);
  const [, setLoading] = useState(true);
  const [days] = useState<number>(30);

  // 按时间窗口（7/30/90 天）拉取统计。趋势图的纵轴上限取「最大提问数」，
  // 避免小数据量时柱子高得离谱。
  const load = useCallback(async (d: number) => {
    setLoading(true);
    try {
      const { data } = await qualitySummaryApi(d);
      setData(data);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(days); }, [load, days]);

  const maxQ = Math.max(1, ...(data?.trend || []).map((t) => t.questions));
  const fb = data?.feedback;

  return (
    <>
      <Row gutter={16}>
        <Col span={6}>
          <Card size="small">
            <Statistic title="提问总数" value={data?.total ?? 0} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              完成 {data?.done ?? 0} · 失败 {data?.failed ?? 0} · 进行中 {data?.in_flight ?? 0}
            </Text>
            <Progress
              size="small" style={{ marginTop: 4 }}
              percent={data?.done_rate != null ? +(data.done_rate * 100).toFixed(1) : 0}
              status="normal"
            />
          </Card>
        </Col>
        <Col span={6}>
          <Card size="small">
            <Statistic
              title="引用校验通过率"
              value={pct(data?.citation.pass_rate)}
              suffix={null}
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              {data?.citation.verified ?? 0} / {data?.citation.checked ?? 0} 处代码引用
              （{data?.citation.questions ?? 0} 个分析轮）
            </Text>
          </Card>
        </Col>
        <Col span={6}>
          <Card size="small">
            <Statistic
              title="一轮解决率"
              value={pct(data?.conversations.first_try_resolved_rate)}
              suffix={null}
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              {data?.conversations.single_round ?? 0} 个会话一轮即止 / 共{" "}
              {data?.conversations.total ?? 0} 个
            </Text>
          </Card>
        </Col>
        <Col span={6}>
          <Card size="small">
            <Statistic title="平均 Token / 轮" value={data?.avg_tokens ?? "—"} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              平均 {data?.avg_rounds ?? "—"} 轮工具调用
              {data?.avg_duration_seconds != null &&
                ` · 平均用时 ${Math.round(data.avg_duration_seconds)} 秒`}
            </Text>
          </Card>
        </Col>
      </Row>

      <Row gutter={16} style={{ marginTop: 16 }}>
        <Col span={14}>
          <Card size="small" title="每日提问量（近窗口）">
            <div style={{ display: "flex", alignItems: "flex-end", gap: 2, height: 140 }}>
              {(data?.trend || []).map((t) => (
                <div
                  key={t.day}
                  title={`${t.day}：${t.questions} 问 / ${t.tokens} tokens`}
                  style={{
                    flex: 1, minWidth: 4,
                    height: `${Math.max(2, (t.questions / maxQ) * 100)}%`,
                    background: t.questions > 0 ? "#1677ff" : "#f0f0f0",
                    borderRadius: 2,
                  }}
                />
              ))}
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {data?.trend?.[0]?.day} ~ {data?.trend?.[data.trend.length - 1]?.day}（悬停查看单日明细）
            </Text>
          </Card>
        </Col>
        <Col span={10}>
          <Card size="small" title="用户反馈分布" style={{ marginBottom: 16 }}>
            <Space size={16} wrap>
              <Statistic title="有帮助" value={fb?.good ?? 0} valueStyle={{ color: "#3f8600" }} />
              <Statistic title="部分正确" value={fb?.partial ?? 0} valueStyle={{ color: "#d48806" }} />
              <Statistic title="有误" value={fb?.bad ?? 0} valueStyle={{ color: "#cf1322" }} />
              <Statistic title="反馈率" value={pct(fb?.feedback_rate)} suffix={null} />
            </Space>
            <div style={{ marginTop: 8 }}>
              <Tooltip title="同会话内相邻两条提问相似度超阈值，视为「换个说法再问一次」。显式反馈覆盖率低，这是最强的隐性不满信号（辅助证据，不参与评分）">
                <Statistic
                  title="疑似换措辞重问"
                  value={data?.rephrase?.count ?? 0}
                  suffix={data?.rephrase?.rate != null
                    ? <span style={{ fontSize: 12, color: "#888" }}>（{pct(data.rephrase.rate)}）</span>
                    : null}
                />
              </Tooltip>
            </div>
            <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 8 }}>
              反馈率 = 有反馈的分析轮 / 完成的分析轮（反馈是主动行为，偏低属正常）；
              「有误 + 部分正确」可在「坏例清单」页签下钻。
            </Text>
          </Card>
          <Card size="small" title="结论置信度分布">
            {["high", "medium", "low"].map((k) => {
              const n = data?.confidence?.[k] ?? 0;
              const total = Object.values(data?.confidence || {}).reduce((a, b) => a + b, 0);
              return (
                <div key={k} style={{ marginBottom: 8 }}>
                  <Tag color={CONF_COLOR[k]}>{CONF_TEXT[k]}</Tag>
                  <Text>{n}</Text>
                  <Progress
                    size="small"
                    percent={total ? +((n / total) * 100).toFixed(1) : 0}
                    showInfo={false}
                  />
                </div>
              );
            })}
          </Card>
        </Col>
      </Row>

      <Row gutter={16} style={{ marginTop: 16 }}>
        <Col span={24}>
          <Card size="small" title="提问最多的项目">
            <ResizableTable
              rowKey="name" size="small" pagination={false}
              dataSource={data?.top_projects || []}
              columns={[
                { title: "项目", dataIndex: "name", ellipsis: true },
                { title: "提问数", dataIndex: "count", width: 80 },
              ]}
              locale={{ emptyText: "暂无数据" }}
            />
          </Card>
        </Col>
      </Row>

      <Row gutter={16} style={{ marginTop: 16 }}>
        <Col span={8}>
          <Card size="small">
            <Statistic title="工具调用成功率" value={pct(data?.tools.success_rate)} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              共 {data?.tools.calls ?? 0} 次调用（重复调用不计为失败）
            </Text>
          </Card>
        </Col>
        <Col span={8}>
          <Card size="small">
            <Statistic title="参数错误率" value={pct(data?.tools.invalid_argument_rate)} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              上升说明模型对工具 schema 的理解变模糊，优先检查提示词
            </Text>
          </Card>
        </Col>
        <Col span={8}>
          <Card size="small">
            <Statistic
              title="平均工具耗时"
              value={data?.tools.avg_duration_ms ?? "—"}
              suffix={data?.tools.avg_duration_ms != null ? "ms" : undefined}
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              单次工具执行（不含模型推理）
            </Text>
          </Card>
        </Col>
      </Row>

      <Card size="small" title="指标口径" style={{ marginTop: 16 }}>
        <ul style={{ margin: 0, paddingLeft: 20, color: "#888", fontSize: 12, lineHeight: 1.8 }}>
          <li>完成率：done 状态提问 / 全部提问（含会话内每轮追问）。</li>
          <li>引用校验通过率：结论中「文件 + 行号」回查真实代码的通过比例（分析时写入 citation_check 字段）。</li>
          <li>一轮解决率：会话第一轮分析后用户未再追问的比例；多轮追问可能是深挖，也可能是首轮未答准。</li>
          <li>工具调用成功率 / 参数错误率：从过程快照的 tool 事件聚合；参数错误含非法 JSON 与 schema 校验失败。</li>
          <li>反馈率：收到用户反馈的分析轮占已完成分析轮的比例（good/partial/bad 在对话页结论下方提交）。</li>
          <li>会话性回应（answer_type=chat）不计入分析类统计；测试集跑批生成的提问不计入本页全部口径。</li>
        </ul>
      </Card>
    </>
  );
}

const VERDICT_COLOR: Record<string, string> = { good: "green", partial: "gold", bad: "red" };
const VERDICT_LABEL: Record<string, string> = {
  good: "有帮助", partial: "部分正确", bad: "有误",
};

/** 坏例清单：三类信号（用户标注 / 引用疑似 / 分析失败），处置状态机 + 一键转测试用例 */
function BadcaseView() {
  const [signal, setSignal] = useState<"marked" | "citation" | "failed">("marked");
  const [days, setDays] = useState<number>(30);
  const [data, setData] = useState<Paged<BadcaseItem> | null>(null);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [converting, setConverting] = useState<number | null>(null);
  // 处置弹窗：null=关闭；否则为当前处理的坏例行
  const [triaging, setTriaging] = useState<BadcaseItem | null>(null);
  const [triageForm] = Form.useForm();
  const [triageSaving, setTriageSaving] = useState(false);

  const load = useCallback(async (s: string, d: number, p: number) => {
    setLoading(true);
    try {
      const { data } = await badcasesApi({
        signal: s as any, days: d, page: p, page_size: 20,
      });
      setData(data);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(signal, days, page); }, [load, signal, days, page]);

  const convert = async (qid: number) => {
    setConverting(qid);
    try {
      const { data } = await convertBadcaseApi(qid);
      message.success(data.message + "（到「测试集」页完善评分期望）");
      load(signal, days, page);
    } catch {
      /* 拦截器已提示 */
    } finally {
      setConverting(null);
    }
  };

  const openTriage = (r: BadcaseItem) => {
    setTriaging(r);
    triageForm.setFieldsValue({
      cause: r.badcase_cause || undefined,
      note: r.badcase_note || "",
    });
  };

  const saveTriage = async () => {
    if (!triaging) return;
    const v = await triageForm.validateFields();
    setTriageSaving(true);
    try {
      await triageBadcaseApi(triaging.question_id, {
        status: "triaged",
        cause: v.cause || "",
        note: v.note || "",
      });
      message.success("已归因");
      setTriaging(null);
      load(signal, days, page);
    } catch {
      /* 拦截器已提示 */
    } finally {
      setTriageSaving(false);
    }
  };

  const ignore = async (qid: number) => {
    try {
      await triageBadcaseApi(qid, { status: "ignored" });
      message.success("已忽略，可在「已忽略」筛选中找回");
      load(signal, days, page);
    } catch {
      /* 拦截器已提示 */
    }
  };

  // 索引状态列：归因最关键的证据——「索引过期/未建」的坏例先重建索引再说
  const indexCell = (r: BadcaseItem) => {
    if (!r.index_info) return "—";
    if (r.index_info.missing)
      return <Tooltip title="该分支从未构建语义索引"><Tag color="red">未建索引</Tag></Tooltip>;
    if (r.index_info.stale)
      return (
        <Tooltip title={`索引 @${r.index_info.indexed_commit.slice(0, 8)}，分支最新 @${r.index_info.head_commit.slice(0, 8)}`}>
          <Tag color="orange">索引过期</Tag>
        </Tooltip>
      );
    return <Tooltip title="索引与分支最新提交一致"><Tag color="green">最新</Tag></Tooltip>;
  };

  return (
    <>
      <Space style={{ marginBottom: 12 }} wrap>
        <Segmented
          value={signal}
          onChange={(v) => { setSignal(v as any); setPage(1); }}
          options={[
            { label: "用户标注", value: "marked" },
            { label: "引用校验疑似", value: "citation" },
            { label: "分析失败", value: "failed" },
          ]}
        />
        <Segmented
          value={days} onChange={(v) => { setDays(v as number); setPage(1); }}
          options={[
            { label: "近 7 天", value: 7 },
            { label: "近 30 天", value: 30 },
            { label: "近 90 天", value: 90 },
          ]}
        />
      </Space>
      <Table
        rowKey="question_id" size="small" loading={loading}
        dataSource={data?.items || []}
        pagination={{
          current: page, pageSize: 20, total: data?.total ?? 0,
          onChange: (p) => setPage(p), showTotal: (t) => `共 ${t} 条`,
        }}
        columns={[
          {
            title: "提问", dataIndex: "content", ellipsis: true, width: 240,
            render: (v, r) => (
              <Tooltip title={v}>
                <span>
                  {v || "（仅截图提问）"}
                  {r.rephrase_suspect && (
                    <Tooltip title="与本会话上一问相似度超阈值——用户可能只是换个说法在重问同一个问题">
                      <Tag color="geekblue" style={{ marginLeft: 6 }}>疑似重问</Tag>
                    </Tooltip>
                  )}
                  {r.converted_case_id && (
                    <Tag color="purple" style={{ marginLeft: 6 }}>已转用例</Tag>
                  )}
                </span>
              </Tooltip>
            ),
          },
          { title: "项目", dataIndex: "project_name", width: 120, ellipsis: true },
          { title: "分支", dataIndex: "branch", width: 110, ellipsis: true },
          {
            title: "用户标注", dataIndex: "feedback", width: 110,
            render: (_, r) =>
              r.feedback ? (
                <Space size={4} wrap>
                  <Tag color={VERDICT_COLOR[r.feedback.verdict]}>
                    {VERDICT_LABEL[r.feedback.verdict]}
                  </Tag>
                  {r.feedback.reason_tags.length > 0 && (
                    <Tooltip title={r.feedback.reason_tags.join("、")}>
                      <span style={{ fontSize: 12, color: "#888" }}>
                        {r.feedback.reason_tags.length} 项原因
                      </span>
                    </Tooltip>
                  )}
                </Space>
              ) : "—",
          },
          {
            title: "引用校验", dataIndex: "citation_suspect", width: 90,
            render: (_, r) =>
              r.citation_suspect
                ? <Tag color="orange">{r.citation_suspect.verified}/{r.citation_suspect.checked}</Tag>
                : "—",
          },
          { title: "索引", dataIndex: "index_info", width: 90, render: indexCell },
          {
            title: "处置", dataIndex: "badcase_status", width: 90,
            render: (v: string, r) => {
              const st = BC_STATUS[v] || BC_STATUS.open;
              return (
                <Tooltip title={r.badcase_note || undefined}>
                  <Space size={4}>
                    <Tag color={st.color}>{st.label}</Tag>
                    {r.badcase_cause && (
                      <Tag style={{ marginRight: 0 }}>
                        {BC_CAUSE[r.badcase_cause] || r.badcase_cause}
                      </Tag>
                    )}
                  </Space>
                </Tooltip>
              );
            },
          },
          {
            title: "状态", dataIndex: "status", width: 80,
            render: (v, r) =>
              v === "failed" ? <Tooltip title={r.error}><Tag color="red">失败</Tag></Tooltip> : "完成",
          },
          { title: "提问人", dataIndex: "username", width: 90 },
          { title: "时间", dataIndex: "created_at", width: 150,
            render: (v) => (v ? new Date(v).toLocaleString() : "—") },
          {
            title: "操作", width: 170,
            render: (_, r) => (
              <Space size={0}>
                {!r.converted_case_id && (
                  <Button
                    size="small" type="link" style={{ padding: 0 }}
                    loading={converting === r.question_id}
                    onClick={() => convert(r.question_id)}
                  >
                    转用例
                  </Button>
                )}
                <Button
                  size="small" type="link" style={{ padding: 0, marginLeft: 8 }}
                  onClick={() => openTriage(r)}
                >
                  {r.badcase_status === "triaged" ? "改判" : "归因"}
                </Button>
                {r.badcase_status !== "ignored" && (
                  <Button
                    size="small" type="link" style={{ padding: 0, marginLeft: 8 }}
                    onClick={() => ignore(r.question_id)}
                  >
                    忽略
                  </Button>
                )}
              </Space>
            ),
          },
        ]}
      />
      <Text type="secondary" style={{ fontSize: 12 }}>
        口径：用户标注 = 反馈「有误 / 部分正确」；引用校验疑似 = 结论引用回查未全过
        （verified &lt; checked）；分析失败 = 状态 failed。「索引过期 / 未建索引」的坏例
        先重建索引再复现，别急着调检索参数；疑似重问是隐性不满信号（辅助证据）。
      </Text>

      {/* 归因弹窗：状态 → triaged，可反复改判 */}
      <Modal
        open={!!triaging}
        title={`坏例归因（提问 #${triaging?.question_id ?? ""}）`}
        okText="提交归因"
        cancelText="取消"
        confirmLoading={triageSaving}
        onCancel={() => setTriaging(null)}
        onOk={saveTriage}
      >
        <Form form={triageForm} layout="vertical">
          <Form.Item
            name="cause" label="归因（哪个环节出的问题）"
            extra="「索引过期」先重建索引复现，再决定是否继续追检索/生成的问题"
          >
            <Select
              allowClear placeholder="选择环节"
              options={Object.entries(BC_CAUSE).map(([value, label]) => ({ value, label }))}
            />
          </Form.Item>
          <Form.Item name="note" label="备注（可选）">
            <Input.TextArea
              rows={3} maxLength={2000}
              placeholder="处理思路 / 复现结论 / 重建索引后的表现…"
            />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}

/** 质量页外壳：报表 + 坏例清单两个页签 */
export default function AdminQuality() {
  return (
    <Card
      title="质量与坏例"
      styles={{ body: { paddingTop: 8 } }}
    >
      <Tabs
        defaultActiveKey="report"
        items={[
          { key: "report", label: "质量报表", children: <ReportView /> },
          { key: "badcases", label: "坏例清单", children: <BadcaseView /> },
        ]}
      />
    </Card>
  );
}
