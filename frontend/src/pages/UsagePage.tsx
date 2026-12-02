// 用量统计页：只读用量台账 token_usages。
//
// 权限：所有登录用户可见；管理员多出三个控件——查看对象下拉、含测试跑批、
// 含 Embedding（后端对 include_embedding 再校验一次，前端限制只是体验）。
// 数据口径：done/failed 都计入；test 与 embedding 默认排除；
// token 消耗"产生即落账"，删除提问/会话/项目不影响这里的数字。
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Card, Checkbox, Col, DatePicker, Row, Select, Space, Spin, Statistic,
  Table, Tag, Tooltip, Typography,
} from "antd";
import * as echarts from "echarts/core";
import { BarChart } from "echarts/charts";
import {
  GridComponent, LegendComponent, TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import dayjs from "dayjs";
import {
  availableModelsApi, currentUser, usageOverviewApi, usageProjectsApi,
  usageQuestionsApi, usageViewableUsersApi,
  type UsageOverview, type UsageQuestionRow, type ViewableUser,
} from "../api";

// echarts 按需引入：只带柱状图 + 网格/提示/图例 + canvas 渲染，
// 避免整包（约 1MB）进 bundle——本项目依赖一直很克制，不破例。
echarts.use([BarChart, GridComponent, TooltipComponent, LegendComponent, CanvasRenderer]);

const { Text } = Typography;

const fmt = (n: number) => (n || 0).toLocaleString();
// 大数缩写：卡片与表格里的千/万级 token 不需要逐位展示
const short = (n: number) => {
  if (!n) return "0";
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + "M";
  if (n >= 1_000) return (n / 1_000).toFixed(1) + "k";
  return String(n);
};

type RangeKey = "today" | "7d" | "30d" | "90d" | "custom";

/** 本地时区相对 UTC 的偏移（分钟）：GMT+8 → 480。按天分桶要靠它，否则
 *  晚上 8 点后的消耗会被记到「次日」。 */
const tzOffset = () => -new Date().getTimezoneOffset();

export default function UsagePage() {
  const navigate = useNavigate();
  const me = currentUser();
  const isAdmin = me?.role === "admin" || me?.role === "super_admin";

  const [rangeKey, setRangeKey] = useState<RangeKey>("30d");
  const [customRange, setCustomRange] = useState<[dayjs.Dayjs, dayjs.Dayjs] | null>(null);
  const [model, setModel] = useState<string>("");
  // 0 = 我自己，-1 = 全部可查看账号，>0 = 指定用户
  const [viewUserId, setViewUserId] = useState<number>(0);
  const [includeTest, setIncludeTest] = useState(false);
  const [includeEmbedding, setIncludeEmbedding] = useState(false);
  const [projectId, setProjectId] = useState<number | undefined>(undefined);

  const [overview, setOverview] = useState<UsageOverview | null>(null);
  const [models, setModels] = useState<{ model: string }[]>([]);
  const [users, setUsers] = useState<ViewableUser[]>([]);
  const [projects, setProjects] = useState<{ id: number; name: string }[]>([]);
  const [rows, setRows] = useState<UsageQuestionRow[]>([]);
  const [rowTotal, setRowTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);

  const chartRef = useRef<HTMLDivElement>(null);
  const chartInst = useRef<echarts.ECharts | null>(null);

  const rangeParams = useMemo(() => {
    if (rangeKey === "custom" && customRange) {
      return {
        start: customRange[0].startOf("day").toISOString(),
        end: customRange[1].endOf("day").toISOString(),
      };
    }
    const days = rangeKey === "today" ? 1 : rangeKey === "7d" ? 7
      : rangeKey === "90d" ? 90 : 30;
    return { days: rangeKey === "today" ? 1 : days };
  }, [rangeKey, customRange]);

  const baseParams = useMemo(() => ({
    ...rangeParams,
    model: model || undefined,
    // viewUserId：0 = 我自己（不传筛选），-1 = 全部（后端 all_users，仅 admin+），>0 = 指定用户
    user_id: viewUserId && viewUserId > 0 ? viewUserId : undefined,
    all_users: viewUserId === -1 || undefined,
    include_test: includeTest,
    include_embedding: includeEmbedding,
    tz_offset: tzOffset(),
  }), [rangeParams, model, viewUserId, includeTest, includeEmbedding]);

  useEffect(() => {
    if (isAdmin) {
      usageViewableUsersApi().then((r) => setUsers(r.data.items)).catch(() => {});
      availableModelsApi().then((r) =>
        setModels(r.data.items.map((m) => ({ model: m.model })))
      ).catch(() => {});
    } else {
      availableModelsApi().then((r) =>
        setModels(r.data.items.map((m) => ({ model: m.model })))
      ).catch(() => {});
    }
    usageProjectsApi().then((r) => setProjects(r.data.items)).catch(() => {});
  }, [isAdmin]);

  useEffect(() => {
    setLoading(true);
    Promise.all([
      usageOverviewApi(baseParams),
      usageQuestionsApi({ ...baseParams, project_id: projectId, page, page_size: 10 }),
    ])
      .then(([o, q]) => {
        setOverview(o.data);
        setRows(q.data.items);
        setRowTotal(q.data.total);
      })
      .finally(() => setLoading(false));
  }, [baseParams, projectId, page]);

  // 每日趋势：echarts 堆叠柱状图（输入在下、输出在上——输入是重头，贴轴好比较）
  useEffect(() => {
    if (!chartRef.current || !overview) return;
    if (!chartInst.current) {
      chartInst.current = echarts.init(chartRef.current);
      const onResize = () => chartInst.current?.resize();
      window.addEventListener("resize", onResize);
    }
    const days = overview.by_day;
    chartInst.current.setOption({
      tooltip: {
        trigger: "axis",
        valueFormatter: (v: number) => fmt(v),
      },
      legend: { data: ["输入", "输出"], top: 0, textStyle: { fontSize: 12 } },
      grid: { left: 56, right: 16, top: 28, bottom: 24 },
      xAxis: {
        type: "category",
        data: days.map((d) => d.day.slice(5)),
        axisLabel: { fontSize: 11 },
      },
      yAxis: {
        type: "value",
        axisLabel: { fontSize: 11, formatter: (v: number) => short(v) },
        splitLine: { lineStyle: { opacity: 0.4 } },
      },
      series: [
        { name: "输入", type: "bar", stack: "t", data: days.map((d) => d.prompt),
          itemStyle: { color: "#5B8FF9" }, barMaxWidth: 26 },
        { name: "输出", type: "bar", stack: "t", data: days.map((d) => d.completion),
          itemStyle: { color: "#5AD8A6" }, barMaxWidth: 26 },
      ],
    });
  }, [overview]);

  useEffect(() => () => {
    chartInst.current?.dispose();
    chartInst.current = null;
  }, []);

  const totals = overview?.totals;
  const emb = overview?.embedding;

  const detailCols = [
    {
      title: "时间", dataIndex: "created_at", width: 140,
      render: (v: string | null) => (v ? dayjs(v).format("MM-DD HH:mm") : "-"),
    },
    {
      title: "提问", dataIndex: "excerpt", ellipsis: true,
      render: (v: string, r: UsageQuestionRow) => (
        r.conversation_id ? (
          <a onClick={() => navigate(`/conversations/${r.conversation_id}`)}>{v || "（原文未记录）"}</a>
        ) : (
          <Tooltip title="原提问已删除，这里显示落账时的快照">
            <Text type="secondary" delete>{v || "（原提问已删除）"}</Text>
          </Tooltip>
        )
      ),
    },
    { title: "项目", dataIndex: "project_name", width: 130, ellipsis: true,
      render: (v: string) => v || "-" },
    { title: "模型", dataIndex: "model_name", width: 150, ellipsis: true },
    {
      title: "状态", dataIndex: "status", width: 70,
      render: (v: string, r: UsageQuestionRow) => (
        r.source === "test"
          ? <Tag color="purple">跑批</Tag>
          : v === "done" ? <Tag color="green">完成</Tag>
          : v === "failed" ? <Tag color="red">失败</Tag>
          : <Tag>{v}</Tag>
      ),
    },
    { title: "轮数", dataIndex: "rounds", width: 60, align: "right" as const },
    {
      title: "Token", dataIndex: "tokens_used", width: 120, align: "right" as const,
      render: (v: number, r: UsageQuestionRow) => (
        <Tooltip title={`输入 ${fmt(r.prompt_tokens)} · 输出 ${fmt(r.completion_tokens)}`}>
          <span>{fmt(v)}</span>
        </Tooltip>
      ),
    },
  ];

  if (loading && !overview) {
    return <Spin style={{ display: "block", margin: "120px auto" }} />;
  }

  return (
    <div style={{ padding: 20, maxWidth: 1100, margin: "0 auto" }}>
      {/* 筛选栏 */}
      <Space wrap style={{ marginBottom: 16 }}>
        <Select<RangeKey>
          value={rangeKey}
          style={{ width: 130 }}
          onChange={(v) => { setRangeKey(v); setPage(1); }}
          options={[
            { value: "today", label: "今天" },
            { value: "7d", label: "近 7 天" },
            { value: "30d", label: "近 30 天" },
            { value: "90d", label: "近 90 天" },
            { value: "custom", label: "自定义" },
          ]}
        />
        {rangeKey === "custom" && (
          <DatePicker.RangePicker
            value={customRange}
            onChange={(v) => {
              setCustomRange(v && v[0] && v[1]
                ? [v[0] as dayjs.Dayjs, v[1] as dayjs.Dayjs] : null);
              setPage(1);
            }}
          />
        )}
        <Select
          showSearch
          style={{ width: 200 }}
          value={model}
          onChange={(v) => { setModel(v || ""); setPage(1); }}
          options={[
            { value: "", label: "全部模型" },
            ...models.map((m) => ({ value: m.model, label: m.model })),
          ]}
          optionFilterProp="label"
        />
        {isAdmin && (
          <Select
            showSearch
            style={{ width: 180 }}
            value={viewUserId}
            onChange={(v) => { setViewUserId(v ?? 0); setPage(1); }}
            options={[
              { value: 0, label: "我自己" },
              ...(users.length > 0
                ? [{ value: -1, label: "全部可查看账号" }] : []),
              ...users.map((u) => ({
                value: u.id, label: `${u.username}（${u.role}）`,
              })),
            ]}
          />
        )}
        {isAdmin && (
          <Checkbox checked={includeTest}
            onChange={(e) => { setIncludeTest(e.target.checked); setPage(1); }}>
            含测试跑批
          </Checkbox>
        )}
        {isAdmin && (
          <Tooltip title="Embedding 用量按项目全局统计，不随「查看对象」筛选变化">
            <Checkbox checked={includeEmbedding}
              onChange={(e) => { setIncludeEmbedding(e.target.checked); setPage(1); }}>
              含 Embedding 调用
            </Checkbox>
          </Tooltip>
        )}
        <Text type="secondary" style={{ fontSize: 12 }}>
          统计范围：{overview?.range.start
            ? `${dayjs(overview.range.start).format("YYYY-MM-DD")} ~ ${
               dayjs(overview.range.end).format("YYYY-MM-DD")}` : "-"}
          （时区 GMT{tzOffset() >= 0 ? "+" : ""}{tzOffset() / 60}）
        </Text>
      </Space>

      {/* 汇总卡片 */}
      <Row gutter={12} style={{ marginBottom: 16 }}>
        <Col span={6}>
          <Card size="small">
            <Tooltip title={`输入 ${fmt(totals?.prompt || 0)} · 输出 ${fmt(totals?.completion || 0)}`}>
              <Statistic title="总 Token" value={fmt(totals?.total || 0)} />
            </Tooltip>
            <Text type="secondary" style={{ fontSize: 12 }}>
              输入 {short(totals?.prompt || 0)} · 输出 {short(totals?.completion || 0)}
            </Text>
          </Card>
        </Col>
        <Col span={6}>
          <Card size="small">
            <Statistic title="提问数" value={fmt(totals?.questions || 0)} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              完成 {fmt(totals?.done || 0)} · 失败 {fmt(totals?.failed || 0)}
            </Text>
          </Card>
        </Col>
        <Col span={6}>
          <Card size="small">
            <Statistic title="检索轮数" value={fmt(totals?.rounds || 0)} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              平均 {totals?.questions
                ? (totals.rounds / totals.questions).toFixed(1) : "0"} 轮 / 问
            </Text>
          </Card>
        </Col>
        <Col span={6}>
          <Card size="small">
            <Statistic title="平均每问"
              value={fmt(totals?.avg_per_question || 0)} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              峰值 {short(totals?.peak?.tokens || 0)}
              {totals?.peak?.day
                ? `（${dayjs(totals.peak.day).format("MM-DD")}）` : ""}
            </Text>
          </Card>
        </Col>
      </Row>

      {/* 每日趋势 */}
      <Card size="small" title="每日趋势" style={{ marginBottom: 16 }}>
        <div ref={chartRef} style={{ width: "100%", height: 260 }} />
      </Card>

      {/* 按模型细分（整行）+ Embedding（独立整行，勾选时才出现） */}
      <Card size="small" title="按模型细分" style={{ marginBottom: 16 }}>
        <Table
          size="small" rowKey="model" pagination={false}
          dataSource={overview?.by_model || []}
          columns={[
            { title: "模型", dataIndex: "model", ellipsis: true },
            { title: "提问", dataIndex: "questions", width: 60,
              align: "right" as const },
            { title: "输入", dataIndex: "prompt", width: 90,
              align: "right" as const, render: fmt },
            { title: "输出", dataIndex: "completion", width: 90,
              align: "right" as const, render: fmt },
            { title: "合计", dataIndex: "total", width: 100,
              align: "right" as const, render: (v: number) =>
                <b>{fmt(v)}</b> },
            { title: "占比", dataIndex: "share", width: 70,
              align: "right" as const, render: (v: number) => `${v}%` },
          ]}
        />
      </Card>
      {emb && (
        <Card size="small" title="Embedding 用量（全局）" style={{ marginBottom: 16 }}>
          <Table
            size="small" rowKey="detail" pagination={false}
            dataSource={[
              ...emb.by_detail,
              { detail: "total", name: "总共", calls: emb.by_detail.reduce(
                  (s, d) => s + d.calls, 0),
                prompt: emb.totals.prompt, total: emb.totals.total },
            ]}
            columns={[
              { title: "类型", dataIndex: "name", width: 100,
                render: (v: string, r: any) =>
                  r.detail === "total" ? <b>{v}</b> : v },
              { title: "次数", dataIndex: "calls", width: 70,
                align: "right" as const, render: fmt },
              { title: "Token", dataIndex: "total", width: 100,
                align: "right" as const, render: (v: number, r: any) =>
                  r.detail === "total" ? <b>{fmt(v)}</b> : fmt(v) },
            ]}
          />
          <Text type="secondary" style={{ fontSize: 12 }}>
            {emb.by_model.length > 0 && "模型：" +
              emb.by_model.map((m) => `${m.model}（${short(m.total)}）`).join("、")}
            <br />自台账上线起记录，此前无历史数据。
          </Text>
        </Card>
      )}

      {/* 明细列表 */}
      <Card size="small" title="提问明细">
        <Space wrap style={{ marginBottom: 8 }}>
          <Select
            style={{ width: 200 }}
            value={projectId ?? 0}
            onChange={(v) => { setProjectId(v || undefined); setPage(1); }}
            options={[
              { value: 0, label: "全部项目" },
              ...projects.map((p) => ({ value: p.id, label: p.name })),
            ]}
            optionFilterProp="label" showSearch
          />
          <Text type="secondary" style={{ fontSize: 12 }}>
            点击提问跳回会话；已删除的提问显示落账快照（灰色删除线）。
          </Text>
        </Space>
        <Table
          size="small" rowKey="id"
          dataSource={rows}
          columns={detailCols}
          pagination={{
            current: page, pageSize: 10, total: rowTotal,
            onChange: (p) => setPage(p), showSizeChanger: false,
            showTotal: (t) => `共 ${t} 条`,
          }}
        />
      </Card>

      <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 12 }}>
        {overview?.ledger_note}
      </Text>
    </div>
  );
}
