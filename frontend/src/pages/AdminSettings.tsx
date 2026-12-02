// 系统设置页：定时同步、每日配额、语义检索（embedding）、索引策略。
//
// 实现方式：加载时把服务端配置灌进一堆本地 state（每项一个 useState），
// 保存时只提交「被改动的那一项」（部分更新语义，后端未传字段保持不变）。
// 因此新增配置项要做三件事：加 state、在 load 里赋值、在对应保存按钮的 patch 里带上。
//
// key 一律不回显：服务端只给掩码（末四位），输入框留空表示沿用原 Key。

import { useCallback, useEffect, useState } from "react";
import {
  Alert, Button, Card, Input, InputNumber, Space, Switch, Tag, Tooltip, Typography, message,
} from "antd";
import {
  adminSettingsApi, adminSettingsSyncNowApi, embeddingTestApi, updateAdminSettingsApi,
} from "../api";
import ResizableTable from "../ResizableTable";

const { Text } = Typography;

interface SyncResult {
  project_id: number;
  name: string;
  ok: boolean | null;
  message: string;
}

interface SettingsData {
  auto_sync_enabled: boolean;
  auto_sync_interval_minutes: number;
  daily_question_limit: number;
  last_run_at: string | null;
  last_run_summary: { total: number; ok: number; failed: number } | null;
  last_run_results: SyncResult[];
  auto_index_enabled: boolean;
  hybrid_search: boolean;
  mcp_tool_enabled: boolean;
  embedding_enabled: boolean;
  embedding_configured: boolean;
  embedding_base_url: string;
  embedding_model: string;
  embedding_key_tail: string;
  embedding_dim: number;
  embedding_batch_size: number;
  embedding_concurrency: number;
  index_max_branches_per_project: number;
  index_build_concurrency: number;
  analysis_max_concurrent: number;
}

/** 系统设置（管理端）：定时同步、提问配额、语义索引与 embedding */
export default function AdminSettings() {
  const [data, setData] = useState<SettingsData | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [interval, setInterval] = useState<number>(30);
  const [quota, setQuota] = useState<number>(0);
  // embedding 表单（留空 = 不修改已存值）
  const [embUrl, setEmbUrl] = useState("");
  const [embKey, setEmbKey] = useState("");
  const [embModel, setEmbModel] = useState("");
  const [embBatch, setEmbBatch] = useState(10);
  const [embConc, setEmbConc] = useState(1);
  const [maxBranchIdx, setMaxBranchIdx] = useState(3);
  const [buildConc, setBuildConc] = useState(1);
  const [analysisConc, setAnalysisConc] = useState(2);
  const [testing, setTesting] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await adminSettingsApi();
      setData(data);
      setInterval(data.auto_sync_interval_minutes);
      setQuota(data.daily_question_limit);
      setEmbUrl(data.embedding_base_url || "");
      setEmbModel(data.embedding_model || "");
      setEmbBatch(data.embedding_batch_size ?? 10);
      setEmbConc(data.embedding_concurrency ?? 1);
      setMaxBranchIdx(data.index_max_branches_per_project ?? 3);
      setBuildConc(data.index_build_concurrency ?? 1);
      setAnalysisConc(data.analysis_max_concurrent ?? 2);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  // 保存：只提交被改动的那一项（部分更新），成功后把服务端返回的完整配置重新灌回本地 state，
  // 这样「默认值/掩码」等服务端计算出来的字段不会停留在旧值。
  const save = async (patch: Parameters<typeof updateAdminSettingsApi>[0]) => {
    setSaving(true);
    try {
      const { data } = await updateAdminSettingsApi(patch);
      setData(data);
      setInterval(data.auto_sync_interval_minutes);
      setQuota(data.daily_question_limit);
      setEmbBatch(data.embedding_batch_size);
      setEmbConc(data.embedding_concurrency);
      setMaxBranchIdx(data.index_max_branches_per_project ?? 3);
      setBuildConc(data.index_build_concurrency ?? 1);
      setAnalysisConc(data.analysis_max_concurrent ?? 2);
      message.success("设置已保存");
    } catch { /* 拦截器已提示 */ } finally {
      setSaving(false);
    }
  };

  const syncNow = async () => {
    setSyncing(true);
    try {
      const { data } = await adminSettingsSyncNowApi();
      message.success(data.message);
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setSyncing(false);
    }
  };

  // embedding 连通测试：用当前表单里的地址/Key/模型（不必先保存），成功会回填向量维度。
  const testEmbedding = async () => {
    setTesting(true);
    try {
      const { data } = await embeddingTestApi({
        base_url: embUrl || undefined,
        api_key: embKey || undefined,
        model: embModel || undefined,
      });
      if (data.ok) message.success(data.message);
      else message.error(data.message);
    } catch { /* 拦截器已提示 */ } finally {
      setTesting(false);
    }
  };

  const columns = [
    { title: "项目", dataIndex: "name", width: 240 },
    {
      title: "结果", dataIndex: "ok", width: 110,
      render: (ok: boolean | null) =>
        ok === true ? <Tag color="success">成功</Tag>
          : ok === false ? <Tag color="error">失败</Tag>
            : <Tag>跳过</Tag>,
    },
    { title: "说明", dataIndex: "message", ellipsis: true },
  ];

  return (
    <Card title="系统设置" loading={loading}>
      <Alert
        style={{ marginBottom: 16 }}
        type="info" showIcon
        message="定时同步会对全部项目的 Git 镜像执行 git fetch 并刷新分支列表；与手动同步、「去提问」自动同步互斥，不会互相干扰。"
      />
      <Space direction="vertical" size={12} style={{ display: "flex", marginBottom: 16 }}>
        <Space>
          <Text>定时同步：</Text>
          <Switch
            checked={!!data?.auto_sync_enabled} loading={saving}
            onChange={(v) => save({ auto_sync_enabled: v })}
            checkedChildren="开" unCheckedChildren="关"
          />
          <Text type="secondary">
            {data?.auto_sync_enabled ? "已开启" : "已关闭（仍可手动同步）"}
          </Text>
        </Space>
        <Space>
          <Text>同步间隔：</Text>
          <InputNumber
            min={1} max={1440} value={interval}
            onChange={(v) => setInterval(v || 30)}
            addonAfter="分钟" style={{ width: 140 }}
          />
          <Button type="primary" loading={saving} onClick={() => save({ auto_sync_interval_minutes: interval })}>
            保存间隔
          </Button>
          <Button loading={syncing} onClick={syncNow}>立即同步一轮</Button>
        </Space>
        <Space>
          <Text>每日提问上限：</Text>
          <InputNumber
            min={0} max={10000} value={quota}
            onChange={(v) => setQuota(v || 0)}
            addonAfter="条 / 人 / 天" style={{ width: 170 }}
          />
          <Button loading={saving} onClick={() => save({ daily_question_limit: quota })}>
            保存上限
          </Button>
          <Text type="secondary">0 表示不限制（含追问）</Text>
        </Space>
        <Space>
          <Text>同时分析数：</Text>
          <InputNumber
            min={1} max={16} value={analysisConc}
            onChange={(v) => setAnalysisConc(v || 2)}
            style={{ width: 90 }}
          />
          <Button loading={saving} onClick={() => save({ analysis_max_concurrent: analysisConc })}>
            保存
          </Button>
          <Text type="secondary">
            全局同时运行的提问分析任务数；超出时新提问自动排队（显示「排队中」），
            避免高峰期并发请求把大模型 API 打满限流
          </Text>
        </Space>
        {data?.last_run_at && (
          <Text type="secondary">
            最近一轮：{new Date(data.last_run_at).toLocaleString("zh-CN")}
            {data.last_run_summary && (
              <>　共 {data.last_run_summary.total} 个项目，成功 {data.last_run_summary.ok}，失败 {data.last_run_summary.failed}</>
            )}
          </Text>
        )}
      </Space>

      <Card
        type="inner" title="Agent 工具通道" style={{ marginBottom: 16 }}
        extra={
          <Tooltip title="开启后 Agent 的五个只读工具经 /mcp 的 MCP 协议调用（工具实现仍是同一份，结果与进程内直调完全一致）；关闭则进程内直调。切换对下一次提问立即生效，无需重启。">
            <Space size={4}>
              <Text type="secondary">MCP：</Text>
              <Switch
                checked={!!data?.mcp_tool_enabled} loading={saving}
                onChange={(v) => save({ mcp_tool_enabled: v })}
                checkedChildren="开" unCheckedChildren="关"
              />
            </Space>
          </Tooltip>
        }
      >
        <Text type="secondary">
          工具调用走哪条路：MCP 是把同一批工具按标准协议暴露出来（POST /mcp），
          便于其它客户端复用，也能与进程内直调做 A/B 对照。MCP 不可用时自动回退
          进程内直调，并在进度流里明确提示。
        </Text>
      </Card>

      <Card
        type="inner" title="语义检索" style={{ marginBottom: 16 }}
        extra={
          <Space>
            <Text type="secondary">分析时自动索引：</Text>
            <Switch
              checked={!!data?.auto_index_enabled} loading={saving}
              onChange={(v) => save({ auto_index_enabled: v })}
              checkedChildren="开" unCheckedChildren="关"
            />
            <Text type="secondary">语义检索：</Text>
            <Switch
              checked={!!data?.embedding_enabled} loading={saving}
              onChange={(v) => save({ embedding_enabled: v })}
              checkedChildren="开" unCheckedChildren="关"
            />
            <Tooltip title="语义检索时同时用向量与词法 BM25 两路召回并融合，精确标识符（如 verifyToken）更容易命中；关闭则只用向量">
              <Space size={4}>
                <Text type="secondary">混合检索：</Text>
                <Switch
                  checked={data?.hybrid_search !== false} loading={saving}
                  onChange={(v) => save({ hybrid_search: v })}
                  checkedChildren="开" unCheckedChildren="关"
                />
              </Space>
            </Tooltip>
          </Space>
        }
      >
        <Alert
          style={{ marginBottom: 12 }} type="info" showIcon
          message={
            <>
              配置 OpenAI 兼容的 Embedding 模型（如 text-embedding-3-small、
              bge-m3 等）。启用后 Agent 检索新增「语义搜索」与「符号定位」两种工具；
              开启自动索引后，项目同步完成会自动重建「默认分支 + 已有索引分支」的索引
              （未改动代码的块跨分支复用向量，只有差异块产生调用）。
              代码块内容会发送给 embedding 服务商，注意与「代码外发」约定一致。
            </>
          }
        />
        <Space direction="vertical" size={8} style={{ display: "flex" }}>
          <Space wrap>
            <Text>Base URL：</Text>
            <Input
              value={embUrl} onChange={(e) => setEmbUrl(e.target.value)}
              placeholder="https://api.example.com/v1" style={{ width: 320 }}
            />
            <Text>模型：</Text>
            <Input
              value={embModel} onChange={(e) => setEmbModel(e.target.value)}
              placeholder="text-embedding-3-small" style={{ width: 220 }}
            />
          </Space>
          <Space wrap>
            <Text>API Key：</Text>
            <Input.Password
              value={embKey} onChange={(e) => setEmbKey(e.target.value)}
              placeholder={
                data?.embedding_key_tail
                  ? `已保存（尾号 ${data.embedding_key_tail}），留空则不修改`
                  : "sk-..."
              }
              style={{ width: 320 }}
            />
            <Button
              type="primary" loading={saving}
              onClick={() => save({
                embedding_base_url: embUrl,
                embedding_model: embModel,
                ...(embKey ? { embedding_api_key: embKey } : {}),
              })}
            >
              保存配置
            </Button>
            <Button loading={testing} onClick={testEmbedding}>测试连通</Button>
            <Text type="secondary">
              {data?.embedding_dim
                ? `当前向量维度 ${data.embedding_dim}`
                : "尚未探测维度（测试连通后自动记录）"}
            </Text>
          </Space>
          <Space wrap>
            <Text>单批条数：</Text>
            <InputNumber
              min={1} max={256} value={embBatch}
              onChange={(v) => setEmbBatch(v || 1)}
              style={{ width: 110 }}
            />
            <Text>并发请求：</Text>
            <InputNumber
              min={1} max={16} value={embConc}
              onChange={(v) => setEmbConc(v || 1)}
              style={{ width: 100 }}
            />
            <Button
              loading={saving}
              onClick={() => save({
                embedding_batch_size: embBatch,
                embedding_concurrency: embConc,
              })}
            >
              保存批量设置
            </Button>
            <Text type="secondary" style={{ marginLeft: 12 }}>分支索引保留数：</Text>
            <InputNumber
              min={1} max={10} value={maxBranchIdx}
              onChange={(v) => setMaxBranchIdx(v || 1)}
              style={{ width: 90 }}
            />
            <Button
              loading={saving}
              onClick={() => save({ index_max_branches_per_project: maxBranchIdx })}
            >
              保存
            </Button>
            <Text type="secondary">每个项目最多保留的分支索引份数，超出按最近使用淘汰</Text>
          </Space>
          <Space wrap>
            <Text>构建并发数：</Text>
            <InputNumber
              min={1} max={8} value={buildConc}
              onChange={(v) => setBuildConc(v || 1)}
              style={{ width: 90 }}
            />
            <Button
              loading={saving}
              onClick={() => save({ index_build_concurrency: buildConc })}
            >
              保存
            </Button>
            <Text type="secondary">
              同时进行的索引构建任务数：1 = 所有构建/重建任务串行排队执行；
              调大后允许该数量个任务同时构建，其余仍排队等待
            </Text>
          </Space>
          <Text type="secondary">
            单批条数 = 一次请求送多少条代码块（按服务商 input 上限设置，常见 10 / 16 / 32 / 64）；
            并发请求 = 单个构建任务内同时发出几个请求（1 为串行，调高可显著加快建索引，但更容易触发限频 429）；
            构建并发数 = 同时进行几个索引构建任务（1 为全部串行，推荐在服务商并发上限很低时保持默认）。
            即使设置偏大，系统也会自动从报错中识别服务商上限并即时拆分，不一定会失败。
          </Text>
          <Text type="secondary">
            配置保存后，到「语义索引」页为各项目构建/重建索引；切换 embedding 模型后需重建全部索引。
          </Text>
        </Space>
      </Card>

      <div style={{ marginBottom: 8 }}>
        <Text strong>最近一轮定时同步结果</Text>
      </div>
      <ResizableTable
        rowKey="project_id" columns={columns}
        dataSource={data?.last_run_results || []} size="small"
        pagination={false}
        locale={{ emptyText: "尚未运行过定时同步" }}
      />
    </Card>
  );
}
