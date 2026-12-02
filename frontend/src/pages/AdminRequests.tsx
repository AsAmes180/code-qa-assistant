// 权限审批页：管理员处理用户对产品的访问申请（通过即写授权，拒绝须填原因）。
//
// 状态：pending / approved / rejected / cancelled；页面默认只看待审批，可切全部。
// 审批动作是幂等的：重复点「通过」不会产生重复授权行。

import { useCallback, useEffect, useState } from "react";
import {
  Button, Card, Input, Modal, Radio, Space, Tag, Tooltip, Typography, message,
} from "antd";
import {
  PermissionRequestItem, listPermissionRequestsApi, reviewPermissionRequestApi,
} from "../api";
import ResizableTable from "../ResizableTable";
import { useTableHeight } from "../useTableHeight";

const { Text } = Typography;

const statusTag = (s: string) => {
  const map: Record<string, { color: string; text: string }> = {
    pending: { color: "processing", text: "待审批" },
    approved: { color: "success", text: "已通过" },
    rejected: { color: "error", text: "已拒绝" },
    cancelled: { color: "default", text: "已撤回" },
  };
  const v = map[s] || { color: "default", text: s };
  return <Tag color={v.color}>{v.text}</Tag>;
};

/** 权限审批：管理员处理用户提交的产品权限申请 */
export default function AdminRequests() {
  const [status, setStatus] = useState("pending");
  const [keyword, setKeyword] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [total, setTotal] = useState(0);
  const [rows, setRows] = useState<PermissionRequestItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [rejecting, setRejecting] = useState<PermissionRequestItem | null>(null);
  const [rejectNote, setRejectNote] = useState("");
  const [tableRef, tableHeight] = useTableHeight();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await listPermissionRequestsApi({
        status: status || undefined,
        keyword: keyword || undefined,
        page, page_size: pageSize,
      });
      setRows(data.items);
      setTotal(data.total);
    } finally {
      setLoading(false);
    }
  }, [status, keyword, page, pageSize]);

  useEffect(() => { load(); }, [load]);

  // 通过：直接写授权并置为 approved；拒绝需要弹窗填理由（doReject）。
  const approve = async (r: PermissionRequestItem) => {
    await reviewPermissionRequestApi(r.id, "approve");
    message.success(`已通过，${r.username} 现在可以访问「${r.product_name}」`);
    load();
  };

  // 拒绝：备注必填——审批记录是事后追责/解释的唯一依据。
  const doReject = async () => {
    if (!rejecting) return;
    if (!rejectNote.trim()) {
      message.warning("拒绝时需要填写原因，便于申请人补充后重新申请");
      return;
    }
    await reviewPermissionRequestApi(rejecting.id, "reject", rejectNote.trim());
    message.success("已拒绝该申请");
    setRejecting(null);
    setRejectNote("");
    load();
  };

  const columns = [
    { title: "申请人", dataIndex: "username", width: 130 },
    { title: "申请产品", dataIndex: "product_name", width: 170 },
    {
      title: "申请理由", dataIndex: "reason", ellipsis: true,
      render: (v: string) =>
        v ? (
          <Tooltip title={v} placement="topLeft">
            <span>{v}</span>
          </Tooltip>
        ) : (
          <Text type="secondary">未填写</Text>
        ),
    },
    {
      title: "状态", dataIndex: "status", width: 100, render: statusTag,
    },
    {
      title: "申请时间", dataIndex: "created_at", width: 165,
      render: (t: string | null) => (t ? new Date(t).toLocaleString("zh-CN") : "-"),
    },
    {
      title: "审批信息", width: 220,
      render: (_: any, r: PermissionRequestItem) =>
        r.reviewed_at ? (
          <div style={{ fontSize: 12, lineHeight: 1.6 }}>
            <div>
              {r.reviewer_name || "-"} · {new Date(r.reviewed_at).toLocaleString("zh-CN")}
            </div>
            {r.review_note && (
              <Text type="secondary">备注：{r.review_note}</Text>
            )}
          </div>
        ) : (
          <Text type="secondary">-</Text>
        ),
    },
    {
      title: "操作", width: 150,
      render: (_: any, r: PermissionRequestItem) =>
        r.status === "pending" ? (
          <Space>
            <Button size="small" type="primary" onClick={() => approve(r)}>通过</Button>
            <Button
              size="small" danger
              onClick={() => { setRejecting(r); setRejectNote(""); }}
            >
              拒绝
            </Button>
          </Space>
        ) : (
          <Text type="secondary">已处理</Text>
        ),
    },
  ];

  return (
    <Card
      title="权限审批"
      extra={
        <Space>
          <Radio.Group
            value={status}
            onChange={(e) => { setStatus(e.target.value); setPage(1); }}
            optionType="button"
            options={[
              { value: "pending", label: "待审批" },
              { value: "", label: "全部" },
              { value: "approved", label: "已通过" },
              { value: "rejected", label: "已拒绝" },
              { value: "cancelled", label: "已撤回" },
            ]}
          />
          <Input.Search
            allowClear placeholder="搜索用户名 / 产品名" style={{ width: 220 }}
            onSearch={(v) => { setKeyword(v.trim()); setPage(1); }}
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

      <Modal
        title={`拒绝 ${rejecting?.username || ""} 对「${rejecting?.product_name || ""}」的申请`}
        open={!!rejecting}
        onCancel={() => setRejecting(null)}
        onOk={doReject}
        okText="确认拒绝"
        okButtonProps={{ danger: true }}
        destroyOnClose
      >
        <div style={{ marginBottom: 8 }}>
          <Text type="secondary">
            填写拒绝原因（申请人可在产品列表看到该原因，并据此补充后重新申请）。
          </Text>
        </div>
        <Input.TextArea
          rows={3} maxLength={500} showCount value={rejectNote}
          onChange={(e) => setRejectNote(e.target.value)}
          placeholder="例如：请先完成入职产品培训，或联系直属主管确认使用范围"
        />
      </Modal>
    </Card>
  );
}
