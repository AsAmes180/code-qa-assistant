// 测试集管理页（管理端）：用例管理 + 跑批记录两个页签。
//
// 用例：一条真实提问 + 对答案的硬指标期望（关键词 / 期望文件 / 引用校验 / 置信度）。
//   - 手工创建，或从「质量报表 → 坏例清单」一键转换（source=bad_case 预填问题原文）；
// 跑批：选项目 + 分支 + 模型 → 逐条生成真实提问走完整分析链路 → 评分落库。
//   - 全局串行（后端单飞），执行中 5s 轮询进度；取消在两条用例之间生效。
//
// 期望值编辑采用「标签输入」形式：关键词/文件路径都是 free-tag 输入，
// 不搞 JSON 编辑器——工程人员填的是"我期望结论里出现什么"，不是写代码。

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Button, Card, Input, Modal, Select, Space, Switch,
  Tabs, Tag, Tooltip, Typography, Upload, message,
} from "antd";
import {
  DownloadOutlined, ExperimentOutlined, PlayCircleOutlined, PlusOutlined,
  ReloadOutlined, UploadOutlined,
} from "@ant-design/icons";
import {
  Paged, Project, TestCaseData, TestRunData,
  deleteTestCaseApi, exportTestCasesApi,
  productsApi, projectsApi, testCasesApi, updateTestCaseApi,
} from "../api";
import ResizableTable from "../ResizableTable";
import CaseModal from "../components/testsets/CaseModal";
import RunModal from "../components/testsets/RunModal";
import RunDrawer from "../components/testsets/RunDrawer";
import { THINKING_LABEL, VERDICT_TAG } from "../components/testsets/constants";
import { useTestRunPolling } from "../hooks/useTestRunPolling";
import { useImportCases } from "../hooks/useImportCases";

const { Text } = Typography;

export default function AdminTestSets() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [cases, setCases] = useState<Paged<TestCaseData> | null>(null);
  const [filterProject, setFilterProject] = useState<number | undefined>();
  const [keyword, setKeyword] = useState("");
  const [loading, setLoading] = useState(true);
  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<TestCaseData | null>(null);
  const [runModalOpen, setRunModalOpen] = useState(false);
  const [drawerRun, setDrawerRun] = useState<number | null>(null);
  const [tab, setTab] = useState("cases");

  const loadProjects = useCallback(async () => {
    try {
      // 没有「全量项目」端点：先拉产品，再逐产品拉项目（产品数有限，N+1 可接受）
      const { data: prods } = await productsApi();
      const results = await Promise.all(
        prods.map((p) => projectsApi(p.id).then(({ data }) => data).catch(() => [])),
      );
      setProjects(results.flat());
    } catch { /* 拦截器已提示 */ }
  }, []);

  const loadCases = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await testCasesApi({
        project_id: filterProject, keyword: keyword || undefined, page_size: 100,
      });
      setCases(data);
    } finally {
      setLoading(false);
    }
  }, [filterProject, keyword]);

  // 跑批轮询与批量导入的状态/逻辑抽到 hook；导入成功后回刷用例列表
  const polling = useTestRunPolling();
  const importing = useImportCases(loadCases);
  const { runs, runsLoading, loadRuns } = polling;
  const {
    importOpen, setImportOpen, importProject, setImportProject,
    importCases, importFileName, importing: importingBusy,
    openImport, parseImportFile, doImport,
  } = importing;

  useEffect(() => {
    loadProjects();
  }, [loadProjects]);
  useEffect(() => {
    loadCases();
  }, [loadCases]);

  const projectsWithCases = useMemo(() => {
    const ids = new Set((cases?.items || []).map((c) => c.project_id));
    return projects.filter((p) => ids.has(p.id));
  }, [projects, cases]);

  const handleExport = async () => {
    try {
      const { data } = await exportTestCasesApi(filterProject || undefined);
      const url = URL.createObjectURL(data);
      const a = document.createElement("a");
      a.href = url;
      a.download = `test-cases-${filterProject || "all"}-`
        + new Date().toISOString().slice(0, 10) + ".json";
      a.click();
      URL.revokeObjectURL(url);
      message.success("已导出 JSON（可在其他项目/环境导入）");
    } catch {
      message.error("导出失败");
    }
  };

  const casesTable = (
    <>
      <Space style={{ marginBottom: 12 }} wrap>
        <Button
          type="primary" icon={<PlusOutlined />}
          onClick={() => { setEditing(null); setModalOpen(true); }}
        >
          新建用例
        </Button>
        <Button icon={<DownloadOutlined />} onClick={handleExport}>
          导出 JSON
        </Button>
        <Button
          icon={<UploadOutlined />}
          onClick={() => openImport(filterProject)}
        >
          导入 JSON
        </Button>
        <Select
          allowClear showSearch optionFilterProp="label" style={{ width: 220 }}
          placeholder="按项目过滤"
          value={filterProject}
          options={projectsWithCases.map((p) => ({ value: p.id, label: p.name }))}
          onChange={(v) => setFilterProject(v)}
        />
        <Input.Search
          allowClear style={{ width: 240 }} placeholder="搜索标题 / 问题原文"
          onSearch={(v) => setKeyword(v.trim())}
        />
        <Button icon={<ReloadOutlined />} onClick={loadCases}>刷新</Button>
        <Button
          icon={<ExperimentOutlined />} type="primary" ghost
          disabled={!(cases?.items || []).length}
          onClick={() => setRunModalOpen(true)}
        >
          发起跑批
        </Button>
      </Space>
      <ResizableTable
        rowKey="id" size="small" loading={loading}
        dataSource={cases?.items || []}
        pagination={{ pageSize: 20, showTotal: (t) => `共 ${t} 条` }}
        columns={[
          {
            title: "用例", dataIndex: "title", ellipsis: true,
            render: (v, r) => (
              <Tooltip title={r.content}>
                <Space size={6}>
                  <span style={{ color: "#999" }}>#{r.id}</span>
                  <span>{v || r.content.slice(0, 40)}</span>
                  {r.source === "bad_case" && <Tag color="orange">坏例转换</Tag>}
                  {!r.enabled && <Tag>已停用</Tag>}
                </Space>
              </Tooltip>
            ),
          },
          { title: "项目", dataIndex: "project_name", width: 130, ellipsis: true },
          { title: "分支", dataIndex: "branch", width: 120, ellipsis: true,
            render: (v) => v || "不限" },
          {
            title: "期望", width: 180,
            render: (_, r) => {
              const e = r.expect || {};
              if (e.should_refuse) return <Tag color="volcano">应拒答</Tag>;
              const parts: string[] = [];
              if (e.keywords_all?.length) parts.push(`关键词 ${e.keywords_all.length}`);
              if (e.keywords_any?.length) parts.push(`任一 ${e.keywords_any.length}`);
              if (e.expected_files?.length) parts.push(`文件 ${e.expected_files.length}`);
              if (e.min_confidence) parts.push(`置信 ≥${e.min_confidence}`);
              if (e.require_citation_pass !== false) parts.push("引用全过");
              return parts.length
                ? <Tooltip title={parts.join(" / ")}><span>{parts.join(" / ")}</span></Tooltip>
                : <Text type="secondary" style={{ fontSize: 12 }}>仅验证出结论</Text>;
            },
          },
          {
            title: "最近结果", dataIndex: "last_verdict", width: 110,
            render: (v, r) =>
              v && VERDICT_TAG[v]
                ? (
                  <a onClick={() => { setTab("runs"); setDrawerRun(r.last_run_id!); }}>
                    <Tag color={VERDICT_TAG[v].color}>{VERDICT_TAG[v].label}</Tag>
                  </a>
                )
                : <Text type="secondary" style={{ fontSize: 12 }}>未跑过</Text>,
          },
          { title: "创建人", dataIndex: "created_by_name", width: 90 },
          {
            title: "启用", dataIndex: "enabled", width: 70,
            render: (_, r) => (
              <Switch
                size="small" checked={r.enabled}
                onChange={async (v) => {
                  try {
                    await updateTestCaseApi(r.id, {
                      project_id: r.project_id, branch: r.branch, title: r.title,
                      content: r.content, expect: r.expect, enabled: v,
                    });
                    loadCases();
                  } catch { /* 拦截器已提示 */ }
                }}
              />
            ),
          },
          {
            title: "操作", width: 120,
            render: (_, r) => (
              <Space size={4}>
                <Button size="small" type="link" style={{ padding: 0 }}
                  onClick={() => { setEditing(r); setModalOpen(true); }}>
                  编辑
                </Button>
                <Button
                  size="small" type="link" danger style={{ padding: 0 }}
                  onClick={async () => {
                    Modal.confirm({
                      title: `删除用例 #${r.id}？`,
                      content: "已被跑批引用的用例无法删除（会报错），如不再使用建议停用。",
                      okText: "删除", okButtonProps: { danger: true },
                      cancelText: "取消",
                      onOk: async () => {
                        try {
                          await deleteTestCaseApi(r.id);
                          message.success("已删除");
                          loadCases();
                        } catch { /* 拦截器已提示 */ }
                      },
                    });
                  }}
                >
                  删除
                </Button>
              </Space>
            ),
          },
        ]}
      />
      <Modal
        title="批量导入测试用例"
        open={importOpen}
        okText={importCases.length ? `导入 ${importCases.length} 条` : "导入"}
        okButtonProps={{ disabled: !importCases.length || !importProject }}
        confirmLoading={importingBusy}
        onOk={doImport}
        onCancel={() => setImportOpen(false)}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <div>
            <Text type="secondary" style={{ fontSize: 12, display: "block", marginBottom: 6 }}>
              目标项目（导入文件不含项目信息，落到这里选的项目）
            </Text>
            <Select
              showSearch optionFilterProp="label" style={{ width: "100%" }}
              placeholder="选择项目"
              value={importProject}
              onChange={(v) => setImportProject(v)}
              options={projects.map((p) => ({ value: p.id, label: p.name }))}
            />
          </div>
          <Upload.Dragger
            accept=".json,application/json" maxCount={1} showUploadList={false}
            beforeUpload={(file) => { parseImportFile(file as File); return false; }}
          >
            <p style={{ marginBottom: 4 }}>
              <UploadOutlined /> 点击或拖拽 JSON 文件到此处
            </p>
            <Text type="secondary" style={{ fontSize: 12 }}>
              支持本页「导出 JSON」的格式，也接受裸数组；单次最多 500 条，
              同项目内问题原文完全相同的条目会自动跳过。
            </Text>
          </Upload.Dragger>
          {importFileName && (
            <Text style={{ fontSize: 12 }}>
              已解析：{importFileName} · {importCases.length} 条可用
            </Text>
          )}
        </Space>
      </Modal>
    </>
  );

  const runsTable = (
    <>
      <Space style={{ marginBottom: 12 }} wrap>
        <Button
          icon={<PlayCircleOutlined />} type="primary" ghost
          onClick={() => setRunModalOpen(true)}
        >
          发起跑批
        </Button>
        <Button icon={<ReloadOutlined />} onClick={loadRuns}>刷新</Button>
        <Text type="secondary" style={{ fontSize: 12 }}>
          逐条生成真实提问走完整分析链路，全局串行执行
        </Text>
      </Space>
      <ResizableTable
        rowKey="id" size="small" loading={runsLoading}
        dataSource={runs?.items || []}
        pagination={{ pageSize: 20, showTotal: (t) => `共 ${t} 条` }}
        columns={[
          { title: "#", dataIndex: "id", width: 60 },
          { title: "项目", dataIndex: "project_name", ellipsis: true },
          { title: "分支", dataIndex: "branch", width: 130, ellipsis: true },
          { title: "模型", dataIndex: "model_name", width: 160, ellipsis: true,
            render: (v, r) => `${v || "默认"} / ${THINKING_LABEL[r.thinking] || r.thinking}` },
          {
            title: "状态", dataIndex: "status", width: 90,
            render: (v) => (
              <Tag color={v === "done" ? "green" : v === "failed" ? "red" : "blue"}>
                {v === "done" ? "已完成" : v === "failed" ? "失败" : "执行中"}
              </Tag>
            ),
          },
          {
            title: "通过 / 部分 / 未过", width: 150,
            render: (_, r) => (
              <span style={{ fontSize: 12 }}>
                <Text type="success">{r.passed}</Text> / {r.partial} /{" "}
                <Text type="danger">{r.failed}</Text>
                <Text type="secondary">（共 {r.total}）</Text>
              </span>
            ),
          },
          { title: "Token", dataIndex: "tokens_used", width: 100,
            render: (v) => (v || 0).toLocaleString() },
          { title: "发起人", dataIndex: "created_by_name", width: 90 },
          { title: "时间", dataIndex: "created_at", width: 160,
            render: (v) => (v ? new Date(v).toLocaleString() : "—") },
          {
            title: "操作", width: 100,
            render: (_, r) => (
              <Button size="small" type="link" style={{ padding: 0 }}
                onClick={() => setDrawerRun(r.id)}>
                详情
              </Button>
            ),
          },
        ]}
      />
    </>
  );

  return (
    <Card title="测试集（bad case 回归）" styles={{ body: { paddingTop: 8 } }}>
      <Tabs
        activeKey={tab}
        onChange={(k) => setTab(k)}
        items={[
          { key: "cases", label: "用例管理", children: casesTable },
          { key: "runs", label: "跑批记录", children: runsTable },
        ]}
      />
      <CaseModal
        open={modalOpen}
        editing={editing}
        projects={projects}
        onClose={() => setModalOpen(false)}
        onSaved={loadCases}
      />
      <RunModal
        open={runModalOpen}
        projects={projects}
        cases={cases?.items || []}
        onClose={() => setRunModalOpen(false)}
        onCreated={() => { setTab("runs"); loadRuns(); }}
      />
      <RunDrawer runId={drawerRun} onClose={() => setDrawerRun(null)} />
    </Card>
  );
}
