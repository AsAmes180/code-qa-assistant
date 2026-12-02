// 会话列表页：展示当前用户的会话，支持按产品/项目筛选、搜索与删除。
//
// 有轮次在分析中的会话会带「分析中」标记，用户点进去能看到实时进度（SSE 自动重连）。
// 删除会话会连同其下所有轮次与截图一起清理，属于不可恢复操作，用 Popconfirm 二次确认。

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Button, Card, Input, Popconfirm, Space, Tag, Typography, message,
} from "antd";
import { Link, useNavigate } from "react-router-dom";
import {
  Conversation, conversationsApi, deleteConversationApi,
} from "../api";
import { useTableHeight } from "../useTableHeight";
import ResizableTable from "../ResizableTable";

const { Title, Text } = Typography;

/** 多轮会话列表：进入聊天式会话的入口 */
export default function ConversationsPage() {
  const nav = useNavigate();
  const [tableRef, tableHeight] = useTableHeight(120);
  const [rows, setRows] = useState<Conversation[]>([]);
  const [loading, setLoading] = useState(true);
  const [deleting, setDeleting] = useState<number | null>(null);
  // 服务端分页与按提问内容检索
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(15);
  const [total, setTotal] = useState(0);
  const [keyword, setKeyword] = useState("");
  const pollRef = useRef<any>(null);

  const load = useCallback(async () => {
    try {
      const { data } = await conversationsApi({ page, page_size: pageSize, keyword: keyword || undefined });
      setRows(data.items);
      setTotal(data.total);
      // 有分析中的会话时自动轮询，保持状态/轮数/Token 新鲜
      if (data.items.some((c: Conversation) => c.active)) {
        if (!pollRef.current) {
          pollRef.current = setInterval(load, 5000);
        }
      } else if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
      }
    } finally {
      setLoading(false);
    }
  }, [page, pageSize, keyword]);

  useEffect(() => {
    load();
    return () => { if (pollRef.current) clearInterval(pollRef.current); };
  }, [load]);

  // 删除会话（含其下所有轮次与截图文件），不可恢复，调用前有 Popconfirm 确认。
  const remove = async (id: number) => {
    setDeleting(id);
    try {
      await deleteConversationApi(id);
      message.success("会话已删除");
      // 删掉当前页最后一条时页码要回退，否则受控分页停在空页上（「共 N 个会话」但没有数据）
      if (rows.length === 1 && page > 1) setPage(page - 1);
      else load();
    } catch { /* 拦截器已提示 */ } finally { setDeleting(null); }
  };

  const columns = [
    { title: "会话标题", dataIndex: "title", ellipsis: true },
    { title: "产品", dataIndex: "product_name", width: 110 },
    { title: "项目", dataIndex: "project_name", width: 130, ellipsis: true },
    { title: "分支", dataIndex: "branch", width: 130, ellipsis: true },
    { title: "轮数", dataIndex: "question_count", width: 70, align: "center" as const },
    {
      title: "Token", dataIndex: "tokens_used", width: 100, align: "right" as const,
      render: (v: number) => (v || 0).toLocaleString(),
    },
    {
      title: "状态", dataIndex: "active", width: 90,
      render: (active: boolean) =>
        active ? <Tag color="processing">分析中</Tag> : <Tag>空闲</Tag>,
    },
    {
      title: "最近更新", dataIndex: "updated_at", width: 165,
      render: (t: string) => (t ? new Date(t).toLocaleString("zh-CN") : "-"),
    },
    {
      title: "操作", width: 130,
      render: (_: any, r: Conversation) => (
        <Space size={12}>
          <Link to={`/conversations/${r.id}`}>进入会话</Link>
          <Popconfirm
            title="删除整个会话？"
            description="会话内全部轮次都会删除，且不可恢复"
            okText="删除" cancelText="取消" okButtonProps={{ danger: true }}
            disabled={r.active}
            onConfirm={() => remove(r.id)}
          >
            <Button
              type="link" size="small" danger disabled={r.active}
              loading={deleting === r.id} style={{ padding: 0 }}
            >
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <div>
      <Card>
        <Space align="start" style={{ justifyContent: "space-between", width: "100%" }}>
          <div>
            <Title level={4} style={{ marginTop: 0 }}>多轮会话</Title>
            <Text type="secondary">
              聊天式连续追问：同一产品 / 项目 / 分支上发起会话后，在底部输入框直接追问，
              系统会携带此前轮次的结论继续分析。
            </Text>
          </div>
          <Space>
            <Input.Search
              allowClear placeholder="搜索会话内的提问内容" style={{ width: 240 }}
              onSearch={(v) => { setKeyword(v.trim()); setPage(1); }}
            />
            <Button type="primary" onClick={() => nav("/conversations/new")}>
              新建会话
            </Button>
          </Space>
        </Space>
      </Card>

      <Card style={{ marginTop: 16 }}>
        <div ref={tableRef}>
          <ResizableTable
            rowKey="id" columns={columns} dataSource={rows} size="small"
            loading={loading}
            pagination={{
              current: page, pageSize, total, showSizeChanger: true,
              showTotal: (t) => `共 ${t} 个会话`,
              onChange: (p, ps) => { setPage(p); setPageSize(ps); },
            }}
            scroll={tableHeight ? { y: tableHeight } : undefined}
            onRow={(r: Conversation) => ({
              style: { cursor: "pointer" },
              onClick: (e) => {
                const el = e.target as HTMLElement;
                if (el.closest("a,button,label,.ant-popconfirm")) return;
                nav(`/conversations/${r.id}`);
              },
            })}
          />
        </div>
      </Card>
    </div>
  );
}
