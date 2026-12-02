// 用例编辑弹窗：项目 / 分支 / 标题 / 问题原文 / 期望值 / 启用。
import { useEffect, useState } from "react";
import { Form, Input, Modal, Select, Space, Switch, Typography, message } from "antd";
import { createTestCaseApi, Project, TestCaseData, updateTestCaseApi } from "../../api";
import TagInput from "./TagInput";

const { Text } = Typography;

/** 用例编辑弹窗：项目 / 分支 / 标题 / 问题原文 / 期望值 / 启用 */
export function CaseModal(props: {
  open: boolean;
  editing: TestCaseData | null;
  projects: Project[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  useEffect(() => {
    if (!props.open) return;
    const e = props.editing;
    form.setFieldsValue({
      project_id: e?.project_id,
      branch: e?.branch || "",
      title: e?.title || "",
      content: e?.content || "",
      keywords_all: e?.expect?.keywords_all || [],
      keywords_any: e?.expect?.keywords_any || [],
      expected_files: e?.expect?.expected_files || [],
      require_citation_pass: e?.expect?.require_citation_pass !== false,
      should_refuse: e?.expect?.should_refuse === true,
      min_confidence: e?.expect?.min_confidence || undefined,
      enabled: e ? e.enabled : true,
    });
  }, [props.open, props.editing, form]);

  const save = async () => {
    const v = await form.validateFields();
    const expect = {
      keywords_all: v.keywords_all || [],
      keywords_any: v.keywords_any || [],
      expected_files: v.expected_files || [],
      require_citation_pass: v.require_citation_pass,
      ...(v.should_refuse ? { should_refuse: true } : {}),
      ...(v.min_confidence ? { min_confidence: v.min_confidence } : {}),
    };
    setSaving(true);
    try {
      const payload = {
        project_id: v.project_id,
        branch: v.branch || "",
        title: v.title || "",
        content: v.content,
        expect,
        enabled: !!v.enabled,
      };
      if (props.editing) await updateTestCaseApi(props.editing.id, payload);
      else await createTestCaseApi(payload);
      message.success(props.editing ? "用例已更新" : "用例已创建");
      props.onClose();
      props.onSaved();
    } catch {
      /* 拦截器已提示 */
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      open={props.open}
      title={props.editing ? `编辑用例 #${props.editing.id}` : "新建测试用例"}
      width={720}
      okText="保存"
      cancelText="取消"
      confirmLoading={saving}
      onCancel={props.onClose}
      onOk={save}
      destroyOnClose
    >
      <Form form={form} layout="vertical">
        <Space size={12} style={{ display: "flex" }} align="start">
          <Form.Item
            name="project_id" label="项目" style={{ flex: 1 }}
            rules={[{ required: true, message: "请选择项目" }]}
          >
            <Select
              showSearch optionFilterProp="label" style={{ width: 220 }}
              options={props.projects.map((p) => ({ value: p.id, label: p.name }))}
            />
          </Form.Item>
          <Form.Item
            name="branch" label="建议分支（可空）" style={{ flex: 1 }}
            extra="留空表示不限分支；跑批分支以跑批设置为准"
          >
            <Input placeholder="如 release/2.0" style={{ width: 220 }} />
          </Form.Item>
          <Form.Item name="enabled" label="启用" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Space>
        <Form.Item name="title" label="用例标题（可空，默认取问题前 120 字）">
          <Input placeholder="如：登录接口在并发下的 token 失效逻辑" />
        </Form.Item>
        <Form.Item
          name="content" label="问题原文（跑批时原样作为提问发给分析链路）"
          rules={[{ required: true, message: "请填写问题原文" }]}
        >
          <Input.TextArea rows={3} maxLength={4000} />
        </Form.Item>
        <Text strong style={{ fontSize: 13 }}>评分期望（至少配一项，否则用例只验证「能出结论」）</Text>
        <Space size={12} style={{ display: "flex", marginTop: 8 }} align="start">
          <Form.Item name="keywords_all" label="结论须包含（全部）" style={{ flex: 1 }}>
            <TagInput placeholder="回车添加关键词" />
          </Form.Item>
          <Form.Item name="keywords_any" label="结论须包含（任一）" style={{ flex: 1 }}>
            <TagInput placeholder="回车添加关键词" />
          </Form.Item>
        </Space>
        <Space size={12} style={{ display: "flex" }} align="start">
          <Form.Item name="expected_files" label="引用中须出现的文件" style={{ flex: 1 }}>
            <TagInput placeholder="如 src/auth/token.py" />
          </Form.Item>
          <Form.Item
            name="min_confidence" label="置信度下限（可选）" style={{ width: 180 }}
          >
            <Select
              allowClear placeholder="不限制"
              options={[
                { value: "low", label: "≥ 低" },
                { value: "medium", label: "≥ 中" },
                { value: "high", label: "≥ 高" },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="require_citation_pass" label="引用校验须全过" valuePropName="checked"
          >
            <Switch />
          </Form.Item>
        </Space>
        <Form.Item
          name="should_refuse" label="应拒答（防迎合式幻觉）" valuePropName="checked"
          style={{ marginTop: 4 }}
          extra="勾选后本条用例验证「结论承认没找到且不引用代码」，关键词/文件/引用校验等其他期望不再适用——用于测试语料里没有的问题"
        >
          <Switch />
        </Form.Item>
      </Form>
    </Modal>
  );
}

export default CaseModal;
