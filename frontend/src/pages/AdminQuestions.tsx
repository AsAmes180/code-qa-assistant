// 全部问答（管理员）：跨用户检索历史提问，按用户/产品/项目/状态/关键词/时间过滤。
//
// 只读页面，点开可看结论；分页由后端返回 {items, total}。

import { useCallback, useEffect, useState } from "react";
import {
  Card, Input, Select, Space, Tag, Tooltip, Typography,
} from "antd";
import { Link } from "react-router-dom";
import {
  AdminQuestionItem, adminQuestionsApi, Paged, Product, productsApi,
} from "../api";
import ResizableTable from "../ResizableTable";
import { useTableHeight } from "../useTableHeight";

const { Text } = Typography;

const statusTag = (s: string, error: string) => {
  const map: Record<string, { color: string; text: string }> = {
    queued: { color: "default", text: "排队中" },
    running: { color: "processing", text: "分析中" },
    done: { color: "success", text: "已完成" },
    failed: { color: "error", text: "失败" },
  };
  const v = map[s] || { color: "default", text: s };
  return s === "failed" ? (
    <Tooltip title={error || "分析失败"}><Tag color="error">失败</Tag></Tooltip>
  ) : (
    <Tag color={v.color}>{v.text}</Tag>
  );
};

/** 全部问答检索（管理端）：跨用户查看所有提问轮次与用量 */
export default function AdminQuestions() {
  const [rows, setRows] = useState<AdminQuestionItem[]>([]);
  const [products, setProducts] = useState<Product[]>([]);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [total, setTotal] = useState(0);
  const [keyword, setKeyword] = useState("");
  const [status, setStatus] = useState<string | undefined>();
  const [productId, setProductId] = useState<number | undefined>();
  const [tableRef, tableHeight] = useTableHeight();

  // 列表加载：筛选条件变化时回到第 1 页；翻页只改 page，不重置筛选。
  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data }: { data: Paged<AdminQuestionItem> } = await adminQuestionsApi({
        keyword: keyword || undefined,
        status,
        product_id: productId,
        page,
        page_size: pageSize,
      });
      setRows(data.items);
      setTotal(data.total);
    } finally {
      setLoading(false);
    }
  }, [keyword, status, productId, page, pageSize]);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    productsApi().then(({ data }) => setProducts(data)).catch(() => undefined);
  }, []);

  const columns = [
    { title: "ID", dataIndex: "id", width: 70 },
    { title: "用户", dataIndex: "username", width: 110 },
    {
      title: "产品 / 项目", width: 200, ellipsis: true,
      render: (_: any, r: AdminQuestionItem) => (
        <div style={{ fontSize: 12, lineHeight: 1.6 }}>
          <div>{r.product_name}</div>
          <Text type="secondary">{r.project_name}</Text>
        </div>
      ),
    },
    {
      title: "提问内容", dataIndex: "content", ellipsis: true,
      render: (v: string, r: AdminQuestionItem) => (
        <Tooltip title={v} placement="topLeft">
          <span>
            {r.has_attachments && <Tag style={{ marginRight: 4 }}>截图</Tag>}
            {v || <Text type="secondary">（仅截图）</Text>}
          </span>
        </Tooltip>
      ),
    },
    { title: "分支", dataIndex: "branch", width: 130, ellipsis: true },
    {
      title: "状态", dataIndex: "status", width: 90,
      render: (s: string, r: AdminQuestionItem) => statusTag(s, r.error),
    },
    {
      title: "轮数", dataIndex: "rounds_used", width: 70, align: "center" as const,
    },
    {
      title: "Token", dataIndex: "tokens_used", width: 110, align: "right" as const,
      // 悬停看拆分：输入高＝历史在重复重发（轮次/工具结果过大），输出高＝模型思考开销大
      render: (v: number, r: AdminQuestionItem) => (
        <Tooltip
          title={r.prompt_tokens
            ? `输入 ${(r.prompt_tokens || 0).toLocaleString()} · 输出 ${(r.completion_tokens || 0).toLocaleString()}`
            : undefined}
        >
          <span>{(v || 0).toLocaleString()}</span>
        </Tooltip>
      ),
    },
    {
      title: "提问时间", dataIndex: "created_at", width: 165,
      render: (t: string | null) => (t ? new Date(t).toLocaleString("zh-CN") : "-"),
    },
    {
      title: "操作", width: 100,
      render: (_: any, r: AdminQuestionItem) =>
        r.conversation_id ? (
          <Link to={`/conversations/${r.conversation_id}`}>进入会话</Link>
        ) : (
          <Text type="secondary">-</Text>
        ),
    },
  ];

  return (
    <Card
      title="全部问答"
      extra={
        <Space wrap>
          <Input.Search
            allowClear placeholder="搜索提问内容" style={{ width: 220 }}
            onSearch={(v) => { setKeyword(v.trim()); setPage(1); }}
          />
          <Select
            allowClear placeholder="状态" style={{ width: 120 }} value={status}
            onChange={(v) => { setStatus(v); setPage(1); }}
            options={[
              { value: "queued", label: "排队中" },
              { value: "running", label: "分析中" },
              { value: "done", label: "已完成" },
              { value: "failed", label: "失败" },
            ]}
          />
          <Select
            allowClear showSearch optionFilterProp="label"
            placeholder="产品" style={{ width: 180 }} value={productId}
            onChange={(v) => { setProductId(v); setPage(1); }}
            options={products.map((p) => ({ value: p.id, label: p.name }))}
          />
        </Space>
      }
    >
      <div ref={tableRef}>
        <ResizableTable
          rowKey="id" columns={columns} dataSource={rows} loading={loading}
          size="middle"
          scroll={tableHeight ? { y: tableHeight } : undefined}
          pagination={{
            current: page, pageSize, total, showSizeChanger: true,
            showTotal: (t) => `共 ${t} 条`,
            onChange: (p, ps) => { setPage(p); setPageSize(ps); },
          }}
        />
      </div>
    </Card>
  );
}
