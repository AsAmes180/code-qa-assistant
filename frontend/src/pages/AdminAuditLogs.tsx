// 审计日志页：按操作人/动作/状态码/时间检索写操作与登录事件。
//
// 记录来自后端中间件（所有 POST/PATCH/PUT/DELETE）+ auth 路由的显式事件（登录/失败/锁定），
// 页面只做展示与筛选，不提供删除（审计只增不改）。

import { useCallback, useEffect, useState } from "react";
import {
  Card, Input, Space, Tag, Tooltip, Typography,
} from "antd";
import { auditLogsApi, Paged } from "../api";
import ResizableTable from "../ResizableTable";
import { useTableHeight } from "../useTableHeight";

const { Text } = Typography;

interface AuditItem {
  id: number;
  user_id: number | null;
  username: string;
  action: string;
  method: string;
  target: string;
  detail: string;
  status_code: number;
  ip: string;
  created_at: string | null;
}

const methodColor: Record<string, string> = {
  POST: "blue", PATCH: "gold", PUT: "gold", DELETE: "red",
};

/** 审计日志：全部写操作与登录事件的不可变记录（管理端） */
export default function AdminAuditLogs() {
  const [rows, setRows] = useState<AuditItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [total, setTotal] = useState(0);
  const [keyword, setKeyword] = useState("");
  const [username, setUsername] = useState("");
  const [tableRef, tableHeight] = useTableHeight();

  // 审计日志加载：所有筛选条件都作为查询参数传给后端，前端不做二次过滤（数据量大）。
  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data }: { data: Paged<AuditItem> } = await auditLogsApi({
        keyword: keyword || undefined,
        username: username || undefined,
        page, page_size: pageSize,
      });
      setRows(data.items);
      setTotal(data.total);
    } finally {
      setLoading(false);
    }
  }, [keyword, username, page, pageSize]);

  useEffect(() => { load(); }, [load]);

  const columns = [
    { title: "ID", dataIndex: "id", width: 70 },
    {
      title: "操作人", dataIndex: "username", width: 120,
      render: (v: string) => v || <Text type="secondary">（未登录）</Text>,
    },
    {
      title: "事件", dataIndex: "action", ellipsis: true,
      render: (v: string, r: AuditItem) =>
        v.startsWith("auth.") ? (
          <Tooltip title={r.detail}>
            <Tag color={v === "auth.login" ? "success" : v === "auth.locked" ? "error" : "warning"}>
              {v}
            </Tag>
          </Tooltip>
        ) : (
          <Tooltip title={r.target}>
            <span>
              {r.method && (
                <Tag color={methodColor[r.method] || "default"} style={{ marginRight: 6 }}>
                  {r.method}
                </Tag>
              )}
              {/* 中间件记录的 action 形如 "POST /api/xx"，方法已在左侧标签展示，去重 */}
              {v.startsWith(r.method + " ") ? v.slice(r.method.length + 1) : v}
            </span>
          </Tooltip>
        ),
    },
    {
      title: "结果", dataIndex: "status_code", width: 80,
      render: (c: number) =>
        c >= 200 && c < 300 ? (
          <Tag color="success">{c}</Tag>
        ) : (
          <Tag color="error">{c}</Tag>
        ),
    },
    {
      title: "说明", dataIndex: "detail", ellipsis: true,
      render: (v: string) => v || <Text type="secondary">-</Text>,
    },
    { title: "IP", dataIndex: "ip", width: 130 },
    {
      title: "时间", dataIndex: "created_at", width: 165,
      render: (t: string | null) => (t ? new Date(t).toLocaleString("zh-CN") : "-"),
    },
  ];

  return (
    <Card
      title="审计日志"
      extra={
        <Space>
          <Input.Search
            allowClear placeholder="搜索事件 / 路径" style={{ width: 220 }}
            onSearch={(v) => { setKeyword(v.trim()); setPage(1); }}
          />
          <Input.Search
            allowClear placeholder="按操作人过滤" style={{ width: 160 }}
            onSearch={(v) => { setUsername(v.trim()); setPage(1); }}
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
