// 语义索引管理页：按项目展开看各分支的索引状态，构建 / 强制重建 / 清除 / 检索试跑。
//
// 数据结构是两层：items[]（项目）→ branches[]（分支），默认分支排最前；
// 一个项目可以有多个分支索引，互不影响（分支级索引）。
//
// 刷新策略（改动时注意，这几条都是踩过坑才定下来的）：
// - 平时按 3 秒轮询，只有「存在 running 分支」时才真正发请求；
// - 手动触发构建后 30 秒内**无条件**轮询——因为后台线程可能还没来得及把状态写成
//   running，此时按 running 判断就会永远不启动轮询，界面只能靠手动刷新；
// - 后端在 start_build 里就把状态置为 running(stage=queued)，所以点完立刻能看到变化。

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Alert, Button, Card, Input, Modal, Select, Space, Tag, Tooltip,
  Typography, message,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  branchesApi, indexClearApi, indexRebuildApi, IndexingItem, indexingStatusApi,
  indexSearchTestApi,
} from "../api";
import ResizableTable from "../ResizableTable";
import { useTableHeight } from "../useTableHeight";

const { Text, Paragraph } = Typography;

const STATUS_TAG: Record<string, { color: string; text: string }> = {
  none: { color: "default", text: "未建索引" },
  running: { color: "processing", text: "构建中" },
  ok: { color: "success", text: "正常" },
  error: { color: "error", text: "失败" },
};

type BranchRow = IndexingItem["branches"][number];

/** 索引信息列：分支 @ commit + 统计 + 构建进度 */
// 单个分支的状态展示：状态标签 + 进度（优先用 stats 里的 done/total，排队时显示排队文案）。
function IndexInfo({ row }: { row: BranchRow }) {
  if (row.status === "none") return <Text type="secondary">—</Text>;
  const stats = row.stats;
  const running = row.status === "running";
  let progress = "";
  if (running) {
    if (!stats || stats.stage === "parsing") progress = "　解析代码中…";
    else if (stats.stage === "queued") progress = "　排队等待中（并发数限制）…";
    else if (stats.stage === "reuse") progress = "　准备复用旧向量…";
    else if (stats.total) {
      const done = stats.done ?? 0;
      const pct = Math.floor((done / stats.total) * 100);
      progress =
        `　已处理 ${done}/${stats.total} 块（${pct}%）` +
        (stats.reused ? `，复用 ${stats.reused} 块` : "");
    } else progress = "　向量化中…";
    if (stats?.batch) progress += `　批 ${stats.batch}×${stats.concurrency ?? 1}`;
  }
  return (
    <Text type="secondary" style={{ fontSize: 12 }}>
      @{row.commit.slice(0, 8)}
      {stats && stats.files != null &&
        `　${stats.files} 文件 / ${stats.chunks} 块 / ${stats.symbols} 符号（维度 ${stats.dim}）`}
      {progress}
      {row.status === "error" && (
        <Text type="danger" style={{ fontSize: 12 }}>　{row.error}</Text>
      )}
    </Text>
  );
}

type Handlers = {
  busyKey: string | null;
  embeddingEnabled: boolean;
  onRebuild: (projectId: number, branch: string, wasOk: boolean) => void;
  onClear: (projectId: number, projectName: string, branch: string) => void;
  onTest: (projectId: number, projectName: string, branch: string) => void;
};

/** 展开后的分支级子表格列定义 */
function branchColumns({
  item, busyKey, embeddingEnabled, onRebuild, onClear, onTest,
}: Handlers & { item: IndexingItem }): ColumnsType<BranchRow> {
  return [
    {
      title: "分支", dataIndex: "branch", width: 280,
      render: (v: string, row: BranchRow) => (
        <Space size={6}>
          {row.is_default ? <Tag color="blue">默认</Tag> : <Tag>分支</Tag>}
          <Text strong style={{ fontSize: 12 }}>{v}</Text>
        </Space>
      ),
    },
    {
      title: "状态", dataIndex: "status", width: 90,
      render: (s: string) => {
        const tag = STATUS_TAG[s] || STATUS_TAG.none;
        return <Tag color={tag.color}>{tag.text}</Tag>;
      },
    },
    {
      title: "索引信息", key: "info", ellipsis: true,
      render: (_: unknown, row: BranchRow) => <IndexInfo row={row} />,
    },
    {
      title: "索引时间", dataIndex: "indexed_at", width: 145,
      render: (v: string | null) => (v ? new Date(v).toLocaleString("zh-CN") : "—"),
    },
    {
      title: "最近使用", dataIndex: "last_used_at", width: 145,
      render: (v: string | null) => (v ? new Date(v).toLocaleString("zh-CN") : "—"),
    },
    {
      title: "操作", key: "actions", width: 240,
      render: (_: unknown, row: BranchRow) => (
        <Space size={4}>
          <Tooltip title={row.status === "ok" ? "重新解析并覆盖本分支的索引（未改动代码的块复用已有向量）" : undefined}>
            <Button
              size="small" type="link" disabled={!embeddingEnabled}
              loading={busyKey === `${item.project_id}:${row.branch}` ||
                row.status === "running"}
              onClick={() => onRebuild(item.project_id, row.branch, row.status === "ok")}
            >
              {row.status === "ok" ? "强制重建" : "构建索引"}
            </Button>
          </Tooltip>
          <Button
            size="small" type="link" disabled={row.status !== "ok"}
            onClick={() => onTest(item.project_id, item.project_name, row.branch)}
          >
            检索试跑
          </Button>
          <Button
            size="small" type="link" danger
            disabled={row.status === "running"}
            onClick={() => onClear(item.project_id, item.project_name, row.branch)}
          >
            清除
          </Button>
        </Space>
      ),
    },
  ];
}

/** 语义索引管理（管理端，分支级）：项目展开逐分支重建 / 清除 / 检索试跑 */
export default function AdminIndexing() {
  const [items, setItems] = useState<IndexingItem[]>([]);
  const [embeddingEnabled, setEmbeddingEnabled] = useState(false);
  const [maxBranches, setMaxBranches] = useState(3);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [testOpen, setTestOpen] = useState(false);
  const [testTarget, setTestTarget] = useState<{
    projectId: number; projectName: string; branch: string;
  } | null>(null);
  const [testQuery, setTestQuery] = useState("");
  const [testHits, setTestHits] = useState<{
    file: string; line_start: number; line_end: number;
    symbol: string; score: number; content: string;
  }[]>([]);
  const [testLoading, setTestLoading] = useState(false);
  // 「为其他分支构建索引」弹窗
  const [newOpen, setNewOpen] = useState<IndexingItem | null>(null);
  const [newBranch, setNewBranch] = useState<string | undefined>();
  const [branchOptions, setBranchOptions] = useState<string[]>([]);
  const [branchLoading, setBranchLoading] = useState(false);
  const [tableRef, tableHeight] = useTableHeight();
  const timer = useRef<number | null>(null);
  // 最近一次手动触发构建的时间：触发后的一段时间内无条件轮询，
  // 避免后台线程尚未把状态写成 running 时轮询条件（依赖 running 状态）失效
  const lastTriggerRef = useRef(0);

  const load = useCallback(async () => {
    try {
      const { data } = await indexingStatusApi();
      setItems(data.items);
      setEmbeddingEnabled(data.embedding_enabled);
      setMaxBranches(data.max_branches ?? 3);
    } finally {
      setLoading(false);
    }
  }, []);

  // 轮询判断要用「最新的列表」，但 setState 的 updater 必须是纯函数：
  // 在 updater 里调 load() 会带来副作用（StrictMode 下 updater 双调用 → 每 3 秒发两次请求）。
  // 用 ref 镜像列表，interval 回调里读 ref 即可。
  const itemsRef = useRef<IndexingItem[]>([]);
  useEffect(() => { itemsRef.current = items; }, [items]);

  useEffect(() => {
    load();
    // 有构建中的分支时每 3 秒轮询；此外手动触发构建后的 30 秒内也持续轮询
    //（防止触发后首次拉取仍读到旧状态、轮询条件失效导致不再自动刷新）
    timer.current = window.setInterval(() => {
      const running = itemsRef.current.some((i) =>
        i.branches.some((b) => b.status === "running"));
      if (running || Date.now() - lastTriggerRef.current < 30000) load();
    }, 3000);
    return () => { if (timer.current) window.clearInterval(timer.current); };
  }, [load]);

  // 构建/强制重建：触发后记录时间戳（lastTriggerRef），让轮询在接下来 30 秒内无条件运行。
  // wasOk 决定 force：已正常的索引点「强制重建」才传 true。
  const rebuild = async (
    projectId: number, branch: string, wasOk: boolean,
  ) => {
    setBusyKey(`${projectId}:${branch}`);
    try {
      const { data } = await indexRebuildApi(projectId, branch, wasOk);
      message.success(data.message);
      lastTriggerRef.current = Date.now();
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setBusyKey(null);
    }
  };

  const clear = (projectId: number, projectName: string, branch: string) => {
    Modal.confirm({
      title: `清除「${projectName}」分支 ${branch} 的语义索引？`,
      content: "删除该分支已构建的全部代码块与符号向量；其它分支的索引不受影响。提问中的语义搜索将退回关键词检索，可随时重新构建。",
      okText: "清除", okButtonProps: { danger: true },
      onOk: async () => {
        try {
          const { data } = await indexClearApi(projectId, branch);
          message.success(data.message);
          load();
        } catch { /* 拦截器已提示 */ }
      },
    });
  };

  const openTest = (projectId: number, projectName: string, branch: string) => {
    setTestTarget({ projectId, projectName, branch });
    setTestHits([]);
    setTestQuery("");
    setTestOpen(true);
  };

  // 检索试跑：直接用一段自然语言查该分支索引，结果带相似度，用来判断索引质量。
  const runTest = async () => {
    if (!testTarget || !testQuery.trim()) return;
    setTestLoading(true);
    try {
      const { data } = await indexSearchTestApi(
        testTarget.projectId, testQuery.trim(), testTarget.branch,
      );
      setTestHits(data.items);
    } catch { /* 拦截器已提示 */ } finally {
      setTestLoading(false);
    }
  };

  // 为「尚未建索引」的分支单独构建：拉全部分支后排除已索引的，避免重复建。
  const openNewBranch = async (row: IndexingItem) => {
    setNewOpen(row);
    setNewBranch(undefined);
    setBranchLoading(true);
    try {
      const { data } = await branchesApi(row.project_id);
      const indexed = new Set(row.branches.map((b) => b.branch));
      setBranchOptions(data.map((b) => b.name).filter((n) => !indexed.has(n)));
    } catch { /* 拦截器已提示 */ } finally {
      setBranchLoading(false);
    }
  };

  const buildNewBranch = async () => {
    if (!newOpen || !newBranch) return;
    setBusyKey(`${newOpen.project_id}:${newBranch}`);
    try {
      const { data } = await indexRebuildApi(newOpen.project_id, newBranch, false);
      message.success(data.message);
      setNewOpen(null);
      lastTriggerRef.current = Date.now();
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setBusyKey(null);
    }
  };

  const projectColumns: ColumnsType<IndexingItem> = [
    { title: "项目", dataIndex: "project_name", width: 200 },
    { title: "产品", dataIndex: "product_name", width: 130 },
    {
      title: "分支索引", key: "branches",
      render: (_: unknown, row: IndexingItem) => {
        const bs = row.branches;
        if (!bs.length) return <Text type="secondary">未建立索引</Text>;
        const ok = bs.filter((b) => b.status === "ok").length;
        const running = bs.filter((b) => b.status === "running").length;
        const err = bs.filter((b) => b.status === "error").length;
        return (
          <Text type="secondary" style={{ fontSize: 12 }}>
            共 {bs.length} 份　正常 {ok}
            {running > 0 && `　构建中 ${running}`}
            {err > 0 && <Text type="danger">　失败 {err}</Text>}
          </Text>
        );
      },
    },
    {
      title: "最近同步", dataIndex: "last_synced_at", width: 150,
      render: (v: string | null) => (v ? new Date(v).toLocaleString("zh-CN") : "—"),
    },
    {
      title: "操作", key: "actions", width: 200,
      render: (_: unknown, row: IndexingItem) => (
        <Button
          size="small" type="link"
          disabled={!embeddingEnabled} loading={!!busyKey}
          onClick={() => openNewBranch(row)}
        >
          为其他分支构建索引
        </Button>
      ),
    },
  ];

  return (
    <Card title="语义索引" loading={loading}>
      <Alert
        style={{ marginBottom: 16 }} showIcon
        type={embeddingEnabled ? "info" : "warning"}
        message={
          embeddingEnabled
            ? "每个分支各自维护一份索引，提问时使用所选分支的语义索引（未建索引的分支自动退回关键词检索）。" +
              "项目同步后，默认分支与已有索引的分支会自动重建；未改动代码的块跨分支复用向量，只有差异块产生 embedding 调用。" +
              `每个项目最多保留 ${maxBranches} 份分支索引，超出按最近使用自动淘汰。`
            : "语义检索未启用：请先到「系统设置 → 语义检索」配置并启用 Embedding 模型，再回到本页构建索引。"
        }
      />
      <div ref={tableRef}>
        <ResizableTable
          rowKey="project_id" columns={projectColumns}
          dataSource={items} size="small"
          scroll={tableHeight ? { y: tableHeight } : undefined}
          pagination={false}
          expandable={{
            defaultExpandAllRows: true,
            expandedRowRender: (row) => (
              <ResizableTable
                rowKey="branch" size="small" pagination={false}
                dataSource={row.branches}
                columns={branchColumns({
                  item: row, busyKey, embeddingEnabled,
                  onRebuild: rebuild, onClear: clear, onTest: openTest,
                })}
                locale={{ emptyText: "该项目尚未建立任何分支索引" }}
              />
            ),
          }}
          locale={{ emptyText: "暂无项目" }}
        />
      </div>

      {/* 为其他分支构建索引 */}
      <Modal
        title={`为「${newOpen?.project_name ?? ""}」构建分支索引`}
        open={!!newOpen} onCancel={() => setNewOpen(null)} onOk={buildNewBranch}
        okText="开始构建" okButtonProps={{ disabled: !newBranch, loading: !!busyKey }}
        width={520}
      >
        <Space direction="vertical" size={8} style={{ display: "flex" }}>
          <Space wrap>
            <Text>选择分支：</Text>
            <Select
              showSearch optionFilterProp="label" style={{ minWidth: 280 }}
              placeholder="选择要建立语义索引的分支"
              loading={branchLoading} value={newBranch}
              onChange={setNewBranch}
              options={branchOptions.map((n) => ({ value: n, label: n }))}
            />
          </Space>
          <Text type="secondary" style={{ fontSize: 12 }}>
            发行分支之间代码重合度高，未改动代码的块会跨分支复用已有向量，
            通常只需对差异块调用 embedding。每个项目最多保留 {maxBranches} 份分支索引。
          </Text>
        </Space>
      </Modal>

      {/* 检索试跑 */}
      <Modal
        title={`检索试跑 — ${testTarget?.projectName ?? ""}（${testTarget?.branch ?? ""}）`}
        open={testOpen} onCancel={() => setTestOpen(false)} footer={null} width={760}
      >
        <Space.Compact style={{ width: "100%", marginBottom: 12 }}>
          <Input
            value={testQuery} onChange={(e) => setTestQuery(e.target.value)}
            placeholder="用自然语言描述要找的代码功能，如：登录时校验用户名密码的逻辑"
            onPressEnter={runTest}
          />
          <Button type="primary" loading={testLoading} onClick={runTest}>搜索</Button>
        </Space.Compact>
        <div style={{ maxHeight: 420, overflow: "auto" }}>
          {testHits.length === 0 && !testLoading && (
            <Text type="secondary">输入查询后点击「搜索」查看该分支语义检索的结果。</Text>
          )}
          {testHits.map((h, i) => (
            <Card key={i} size="small" style={{ marginBottom: 8 }}>
              <Paragraph style={{ marginBottom: 4 }} code>
                {h.file}:{h.line_start}-{h.line_end}
                {h.symbol && `　符号[${h.symbol}]`}
                <Tag style={{ marginLeft: 8 }}>相关度 {h.score.toFixed(3)}</Tag>
              </Paragraph>
              <pre style={{
                margin: 0, fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-all",
                maxHeight: 160, overflow: "auto",
              }}>
                {h.content}
              </pre>
            </Card>
          ))}
        </div>
      </Modal>
    </Card>
  );
}
