// 跑批创建弹窗：项目 → 分支（限已建索引） → 模型/档位 → 勾选用例。
import { useEffect, useMemo, useState } from "react";
import { Button, Checkbox, Form, Modal, Select, Space, Tooltip, Typography, message } from "antd";
import {
  AvailableModels, Branch, Project, TestCaseData, availableModelsApi,
  branchesApi, createTestRunApi,
} from "../../api";

const { Text } = Typography;

/** 跑批创建弹窗：项目 → 分支（限已建索引） → 模型/档位 → 勾选用例 */
export function RunModal(props: {
  open: boolean;
  projects: Project[];
  cases: TestCaseData[];
  onClose: () => void;
  onCreated: () => void;
}) {
  const [form] = Form.useForm();
  const [branches, setBranches] = useState<Branch[]>([]);
  const [models, setModels] = useState<AvailableModels | null>(null);
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    if (!props.open) return;
    availableModelsApi().then(({ data }) => setModels(data)).catch(() => undefined);
    form.setFieldsValue({ case_ids: props.cases.filter((c) => c.enabled).map((c) => c.id) });
  }, [props.open, props.cases, form]);

  const onProjectChange = async (pid: number) => {
    form.setFieldValue("branch", undefined);
    form.setFieldValue("case_ids", []);
    setBranches([]);
    try {
      const { data } = await branchesApi(pid);
      setBranches(data);
    } catch { /* 拦截器已提示 */ }
  };

  const create = async () => {
    const v = await form.validateFields();
    setCreating(true);
    try {
      await createTestRunApi({
        project_id: v.project_id,
        branch: v.branch,
        llm_config_id: v.llm_config_id ?? null,
        thinking: v.thinking || "low",
        case_ids: v.case_ids || [],
      });
      message.success("跑批已创建，开始执行");
      props.onClose();
      props.onCreated();
    } catch {
      /* 拦截器已提示（409=已有跑批在执行 / 400=分支无索引等） */
    } finally {
      setCreating(false);
    }
  };

  const pid = Form.useWatch("project_id", form);
  const projectCases = useMemo(
    () => props.cases.filter((c) => c.project_id === pid),
    [props.cases, pid],
  );
  const selectedCases: number[] = Form.useWatch("case_ids", form) || [];

  // 用例勾选快捷操作：全选 / 全不选 / 反选（操作的是当前项目下的用例）
  const selectCases = (mode: "all" | "none" | "invert") => {
    const ids = projectCases.map((c) => c.id);
    if (mode === "all") form.setFieldValue("case_ids", ids);
    else if (mode === "none") form.setFieldValue("case_ids", []);
    else {
      const cur = new Set<number>(form.getFieldValue("case_ids") || []);
      form.setFieldValue("case_ids", ids.filter((id) => !cur.has(id)));
    }
  };

  return (
    <Modal
      open={props.open}
      title="发起跑批"
      width={640}
      okText="开始跑批"
      cancelText="取消"
      confirmLoading={creating}
      onCancel={props.onClose}
      onOk={create}
      destroyOnClose
    >
      <Form form={form} layout="vertical">
        <Space size={12} style={{ display: "flex" }} align="start">
          <Form.Item
            name="project_id" label="项目" style={{ flex: 1 }}
            rules={[{ required: true, message: "请选择项目" }]}
          >
            <Select
              showSearch optionFilterProp="label" style={{ width: 200 }}
              placeholder="选择项目"
              options={props.projects.map((p) => ({ value: p.id, label: p.name }))}
              onChange={onProjectChange}
            />
          </Form.Item>
          <Form.Item
            name="branch" label="分支（须已构建语义索引）" style={{ flex: 1 }}
            rules={[{ required: true, message: "请选择分支" }]}
          >
            <Select
              showSearch style={{ width: 220 }} placeholder="选择分支"
              options={branches.map((b) => ({ value: b.name, label: b.name }))}
            />
          </Form.Item>
        </Space>
        <Space size={12} style={{ display: "flex" }} align="start">
          <Form.Item name="llm_config_id" label="模型配置" style={{ width: 240 }}>
            <Select
              allowClear placeholder="默认配置"
              options={(models?.items || []).map((m) => ({
                value: m.id,
                label: m.is_default ? `${m.name}（默认）` : m.name,
              }))}
            />
          </Form.Item>
          <Form.Item name="thinking" label="思考程度" style={{ width: 160 }}>
            <Select
              placeholder="快速"
              options={(models?.thinking_levels || []).map((t) => ({
                value: t.value, label: t.label,
              }))}
            />
          </Form.Item>
        </Space>
        {/* label 行（不带 name，纯展示）+ 勾选组（带 name 接表单值）分开写：
            带 name 的 Form.Item 只能包一个子元素，塞两个会有绑定失效警告 */}
        <Form.Item
          label={`参与跑批的用例（该项目共 ${projectCases.length} 条）`}
          required style={{ marginBottom: 8 }}
        >
          <Space size={4} wrap>
            <Button size="small" disabled={!projectCases.length}
              onClick={() => selectCases("all")}>全选</Button>
            <Button size="small" disabled={!projectCases.length}
              onClick={() => selectCases("none")}>全不选</Button>
            <Button size="small" disabled={!projectCases.length}
              onClick={() => selectCases("invert")}>反选</Button>
            <Text type="secondary" style={{ fontSize: 12, marginLeft: 4 }}>
              已选 {selectedCases.length} / {projectCases.length}
            </Text>
          </Space>
        </Form.Item>
        <Form.Item
          name="case_ids"
          rules={[{ required: true, message: "至少勾选一条用例" }]}
          style={{ marginBottom: 0 }}
        >
          <Checkbox.Group style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 4 }}>
            {projectCases.map((c) => (
              <Checkbox key={c.id} value={c.id}>
                <Tooltip title={c.content}>
                  <span style={{ fontSize: 13 }}>
                    #{c.id} {c.title || c.content.slice(0, 30)}
                  </span>
                </Tooltip>
              </Checkbox>
            ))}
          </Checkbox.Group>
        </Form.Item>
        <Text type="secondary" style={{ fontSize: 12 }}>
          跑批会逐条生成真实提问走完整分析链路（消耗 Token、不占提问配额）；
          全局同时只允许一个跑批在执行。
        </Text>
      </Form>
    </Modal>
  );
}

export default RunModal;
