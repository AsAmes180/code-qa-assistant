// 产品列表页（普通用户视角）：看自己有哪些产品 / 项目，发起提问或申请权限。
//
// 两条路径：
// - 「去提问」：先调 ensure-sync 做保鲜检查（服务端判断是否需要同步，失败也不阻塞），
//   再跳到 /conversations/new 并带入产品/项目/默认分支；
// - 「申请权限」：无权限时提交申请（同一产品只能有一条待审批），可在本页撤回。

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Button, Card, Input, message, Modal, Space, Tag, Tooltip, Typography,
} from "antd";
import { useNavigate } from "react-router-dom";
import {
  cancelPermissionRequestApi, createPermissionRequestApi, ensureProjectSyncApi,
  myPermissionRequestsApi, PermissionRequestItem, Product, productsApi, Project,
  projectsApi,
} from "../api";
import { useTableHeight } from "../useTableHeight";
import ResizableTable from "../ResizableTable";

const { Text } = Typography;

/** 产品列表（面向普通用户）：产品可展开查看其下项目，「去提问」放在项目行上 */
export default function ProductsPage() {
  const nav = useNavigate();
  const [products, setProducts] = useState<Product[]>([]);
  const [projectsMap, setProjectsMap] = useState<Record<number, Project[]>>({});
  const [loading, setLoading] = useState(true);
  const [expandedKeys, setExpandedKeys] = useState<number[]>([]);
  const [tableRef, tableHeight] = useTableHeight();
  // 「去提问」前正在做同步检查的项目 id（只让这一行按钮转圈）
  const [syncingId, setSyncingId] = useState<number | null>(null);
  // 我在每个产品上的最新一条权限申请：product_id -> 记录
  const [reqMap, setReqMap] = useState<Record<number, PermissionRequestItem>>({});
  // 申请弹窗
  const [applyFor, setApplyFor] = useState<Product | null>(null);
  const [applyReason, setApplyReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  // 首次加载默认展开全部产品，之后保留用户的手动折叠状态
  const initedRef = useRef(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await productsApi();
      setProducts(data);
      // 只对有权限的产品拉项目列表：无权限的接口必 403（全局还会弹错误提示），
      // 且 Promise.all 一损俱损，会把有权限产品的项目也弄丢。
      const results = await Promise.allSettled(
        data.map((p) => (p.has_permission ? projectsApi(p.id) : Promise.resolve({ data: [] }))),
      );
      const map: Record<number, Project[]> = {};
      data.forEach((p, i) => {
        map[p.id] = results[i].status === "fulfilled" ? results[i].value.data : [];
      });
      setProjectsMap(map);
      if (!initedRef.current && data.length > 0) {
        initedRef.current = true;
        setExpandedKeys(data.map((p) => p.id));
      }
    } finally {
      setLoading(false);
    }
  }, []);

  /** 我的申请：同一产品取最新一条，用于展示「审批中 / 已拒绝」 */
  const loadMyRequests = useCallback(async () => {
    try {
      const { data } = await myPermissionRequestsApi();
      const map: Record<number, PermissionRequestItem> = {};
      // 接口按时间倒序，首次出现的即该产品最新一条
      data.forEach((r) => { if (!map[r.product_id]) map[r.product_id] = r; });
      setReqMap(map);
    } catch {
      // 申请状态拿不到不影响看产品列表
    }
  }, []);

  useEffect(() => { load(); loadMyRequests(); }, [load, loadMyRequests]);

  /** 提交权限申请 */
  // 申请权限：成功后刷新「我的申请」，未审批的申请会在按钮位置显示为「待审批」。
  const submitApply = async () => {
    if (!applyFor) return;
    setSubmitting(true);
    try {
      await createPermissionRequestApi(applyFor.id, applyReason.trim());
      message.success("申请已提交，请等待管理员审批");
      setApplyFor(null);
      setApplyReason("");
      loadMyRequests();
    } finally {
      setSubmitting(false);
    }
  };

  /** 撤回待审批的申请 */
  const cancelApply = async (r: PermissionRequestItem) => {
    try {
      await cancelPermissionRequestApi(r.id);
      message.success("已撤回申请");
      loadMyRequests();
    } catch {
      // 全局拦截器已提示
    }
  };

  /**
   * 从项目行发起提问：先让服务端按「服务端时间」判断仓库多久没同步，
   * 超过阈值（默认 5 分钟）就先同步一次再进新会话页，保证问的是最新代码。
   * 检查或同步失败都不拦人：沿用上一次同步的镜像继续提问，只做非阻断提示。
   */
  // 「去提问」：先做保鲜检查（ensure-sync），拿到 fresh/synced/busy/failed 四种结果；
  // 只有 failed 才提示，其余都继续跳转——同步失败不该挡住提问（用上一次的镜像照样能分析）。
  const goAsk = async (productId: number, project: Project) => {
    setSyncingId(project.id);
    try {
      const { data } = await ensureProjectSyncApi(project.id);
      if (data.synced && data.ok) {
        message.success(data.message, 4);
        // 同步完成：顺手更新本行展示的「最近同步」，回来时不必再等刷新
        setProjectsMap((prev) => {
          const next = { ...prev };
          const list = next[productId];
          if (list) {
            next[productId] = list.map((x) =>
              x.id === project.id ? { ...x, last_synced_at: data.last_synced_at } : x,
            );
          }
          return next;
        });
      } else if (data.synced && !data.ok) {
        message.warning(data.message, 6);
      } else if (data.reason === "busy") {
        message.info(data.message, 3);
      }
      // reason === "fresh"：缓存新鲜，静默放行
    } catch {
      message.warning("同步状态检查失败，本次直接使用最近一次同步的代码进入提问", 4);
    } finally {
      setSyncingId(null);
    }
    nav("/conversations/new", { state: { productId, projectId: project.id } });
  };

  // 展开行内的项目表格（每个项目一行，「去提问」在这一层）
  const projectColumns = (product: Product) => [
    { title: "项目", dataIndex: "name", width: 200 },
    {
      title: "描述", dataIndex: "description", ellipsis: true,
      render: (d: string) => d || <Text type="secondary">-</Text>,
    },
    { title: "默认分支", dataIndex: "default_branch", width: 180 },
    {
      title: "最近同步", dataIndex: "last_synced_at", width: 165,
      render: (t: string | null) =>
        t ? new Date(t).toLocaleString("zh-CN") : <Text type="secondary">从未同步</Text>,
    },
    {
      title: "状态", dataIndex: "status", width: 100,
      render: (s: string) => (
        <Tag color={s === "ok" ? "success" : s === "error" ? "error" : "default"}>
          {s === "ok" ? "已同步" : s === "error" ? "同步异常" : "未同步"}
        </Tag>
      ),
    },
    {
      title: "操作", width: 120,
      render: (_: any, r: Project) => {
        const busy = syncingId === r.id;
        const disabled = !product.has_permission || r.status !== "ok" || syncingId !== null;
        const tip = !product.has_permission
          ? "无产品权限，请联系管理员开通后再提问"
          : r.status !== "ok"
            ? "仓库尚未同步，请让管理员在「产品/项目管理」中同步后再提问"
            : "";
        return (
          <Tooltip title={tip}>
            <Button
              size="small" type="primary" disabled={disabled} loading={busy}
              onClick={() => goAsk(product.id, r)}
            >
              {busy ? "检查同步" : "去提问"}
            </Button>
          </Tooltip>
        );
      },
    },
  ];

  const columns = [
    { title: "产品名称", dataIndex: "name", width: 200 },
    { title: "描述", dataIndex: "description", ellipsis: true },
    {
      title: "项目数", dataIndex: "project_count", width: 90,
      render: (n: number) => n ?? "-",
    },
    {
      title: "权限", dataIndex: "has_permission", width: 120,
      render: (v: boolean) =>
        v ? <Tag color="success">已授权</Tag> : <Tag color="default">无权限</Tag>,
    },
    {
      title: "操作", width: 190,
      render: (_: any, r: Product) => {
        if (r.has_permission) {
          return <Text type="secondary" style={{ fontSize: 12 }}>在下方项目中选择提问</Text>;
        }
        const req = reqMap[r.id];
        if (req?.status === "pending") {
          return (
            <Space size={4}>
              <Tooltip title="申请已提交，等待管理员审批">
                <Tag color="processing" style={{ marginInlineEnd: 0 }}>审批中</Tag>
              </Tooltip>
              <Button size="small" type="link" onClick={() => cancelApply(req)}>撤回</Button>
            </Space>
          );
        }
        const tip = req?.status === "rejected"
          ? `上次申请被拒绝${req.review_note ? `：${req.review_note}` : ""}，可补充说明后重新申请`
          : "提交申请后由管理员审批，通过即可查看项目并提问";
        return (
          <Tooltip title={tip}>
            <Button
              size="small"
              onClick={() => { setApplyFor(r); setApplyReason(""); }}
            >
              {req?.status === "rejected" ? "重新申请" : "申请权限"}
            </Button>
          </Tooltip>
        );
      },
    },
  ];

  return (
    <Card title="产品列表">
      <Modal
        title={applyFor ? `申请「${applyFor.name}」的访问权限` : "申请权限"}
        open={!!applyFor}
        onCancel={() => setApplyFor(null)}
        onOk={submitApply}
        okText="提交申请"
        confirmLoading={submitting}
        destroyOnClose
      >
        <div style={{ marginBottom: 8 }}>
          <Text type="secondary">
            说明你的使用场景（例如负责的模块、要排查的问题），便于管理员快速审批。
          </Text>
        </div>
        <Input.TextArea
          rows={4} maxLength={1000} showCount value={applyReason}
          onChange={(e) => setApplyReason(e.target.value)}
          placeholder="选填，例如：负责 X 平台订单模块，需要排查下单流程逻辑"
        />
      </Modal>
      <div ref={tableRef}>
        <ResizableTable
          rowKey="id" columns={columns} dataSource={products} loading={loading}
          scroll={tableHeight ? { y: tableHeight } : undefined}
          expandable={{
            expandedRowKeys: expandedKeys,
            onExpandedRowsChange: (keys) => setExpandedKeys(keys as number[]),
            expandedRowRender: (p: Product) => {
              const list = projectsMap[p.id] || [];
              if (!p.has_permission) {
                return (
                  <div style={{ padding: "4px 8px" }}>
                    <Text type="secondary" style={{ fontSize: 13 }}>
                      你没有「{p.name}」的访问权限，开通权限后即可查看和提问。请联系管理员。
                    </Text>
                  </div>
                );
              }
              return (
                <div style={{ padding: "4px 8px" }}>
                  <div style={{ marginBottom: 8 }}>
                    <Text type="secondary">
                      「{p.name}」下的项目（Git 仓库），共 {list.length} 个
                    </Text>
                  </div>
                  {list.length === 0 ? (
                    <Text type="secondary" style={{ fontSize: 13 }}>
                      该产品下还没有配置项目，请联系管理员在「产品/项目管理」中添加。
                    </Text>
                  ) : (
                    <ResizableTable
                      rowKey="id" columns={projectColumns(p)} dataSource={list}
                      pagination={false} size="small"
                    />
                  )}
                </div>
              );
            },
          }}
        />
      </div>
    </Card>
  );
}
