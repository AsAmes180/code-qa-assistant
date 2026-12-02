// 大模型配置页：多套 OpenAI 兼容配置、默认标记、连通与视觉能力测试。
//
// 权限：admin 只读（没有新增/操作列，页面会提示联系超管），写操作限 super_admin。
// Key 只显示末四位；编辑时留空表示不修改（后端据此保留原密文）。
// 「测试」会顺带探测视觉能力（发一张 8x8 小红图），结果写回 vision_support。

import { useCallback, useEffect, useState } from "react";
import {
  Alert, Button, Card, Form, Input, InputNumber, Modal, Popconfirm, Select, Space,
  Switch, Tag, Tooltip, Typography, message,
} from "antd";
import {
  LlmConfig, LlmConfigInput, createLlmConfigApi, deleteLlmConfigApi, llmConfigsApi,
  testExistingLlmApi, testLlmApi, updateLlmConfigApi,
} from "../api";
import { useTableHeight } from "../useTableHeight";
import ResizableTable from "../ResizableTable";
import { currentUser } from "../App";

const { Text } = Typography;

/** 视觉能力标签：探测结果 + 人工覆盖都体现在这里 */
function visionTag(v?: string, note?: string) {
  const map: Record<string, { color: string; text: string }> = {
    yes: { color: "green", text: "支持图片" },
    no: { color: "default", text: "仅文本" },
    unknown: { color: "orange", text: "未探测" },
  };
  const cfg = map[v || "unknown"] || map.unknown;
  const tag = <Tag color={cfg.color}>{cfg.text}</Tag>;
  return note ? <Tooltip title={note}>{tag}</Tooltip> : tag;
}

export default function AdminLlm() {
  // 大模型配置涉及密钥与费用，只有超级管理员能增删改；管理员只读
  const canEdit = currentUser()?.role === "super_admin";
  const [configs, setConfigs] = useState<LlmConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [modalOpen, setModalOpen] = useState(false);
  // 提交中标记：防止「创建」按钮双击产生两条同名配置
  const [saving, setSaving] = useState(false);
  const [editing, setEditing] = useState<LlmConfig | null>(null);
  const [testing, setTesting] = useState(false);
  const [form] = Form.useForm();
  const [tableRef, tableHeight] = useTableHeight();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await llmConfigsApi();
      setConfigs(data);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const openCreate = () => {
    setEditing(null);
    form.resetFields();
    form.setFieldsValue({
      temperature: 0, max_tokens: 4096, max_agent_rounds: 12, timeout: 120,
      is_default: false, vision_support: "unknown",
    });
    setModalOpen(true);
  };

  // 编辑回填：只回填 base_url/model 等非敏感字段，Key 输入框留空（后端不会下发明文）。
  const openEdit = (c: LlmConfig) => {
    setEditing(c);
    form.setFieldsValue({ ...c, api_key: "" });
    setModalOpen(true);
  };

  // 保存配置：新增时 api_key 必填；编辑时留空表示不修改（后端保留原密文，只更新其它字段）。
  const save = async (values: LlmConfigInput) => {
    if (saving) return;
    setSaving(true);
    try {
      if (editing) {
        await updateLlmConfigApi(editing.id, values);
        message.success("配置已更新");
      } else {
        await createLlmConfigApi(values);
        message.success("配置已创建");
      }
      setModalOpen(false);
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setSaving(false);
    }
  };

  // 测试连通：用表单里当前填的地址/Key/模型（不必先保存），返回连通性 + 视觉能力结论。
  // 视觉三态 unknown/yes/no 的文案在 visionTag 里统一映射。
  const doTest = async () => {
    setTesting(true);
    try {
      // 编辑已有配置且未重新输入 Key 时，用服务端已存密钥测试，明文不经过浏览器
      let data;
      if (editing && !form.getFieldValue("api_key")) {
        ({ data } = await testExistingLlmApi(editing.id));
      } else {
        const values = await form.validateFields();
        ({ data } = await testLlmApi(values));
      }
      const visionText =
        data.vision === "yes" ? "视觉：支持图片输入"
        : data.vision === "no" ? "视觉：仅文本（不支持图片）"
        : "视觉：未探测出结果，可在表单里手动设置";
      message[data.ok ? "success" : "error"]({
        content: (
          <div>
            <div>{data.message}</div>
            <div style={{ marginTop: 4, opacity: 0.85 }}>
              {visionText}
              {data.vision_note ? `（${data.vision_note}）` : ""}
            </div>
          </div>
        ),
        duration: 8,
      });
      // 探测结果会落库到该配置，刷新列表让「视觉能力」列同步
      if (data.ok && editing) load();
    } catch { /* 校验或请求失败 */ } finally { setTesting(false); }
  };

  const columns = [
    { title: "名称", dataIndex: "name", width: 140 },
    { title: "Base URL", dataIndex: "base_url", ellipsis: true },
    { title: "模型", dataIndex: "model", width: 180 },
    {
      title: "视觉能力", dataIndex: "vision_support", width: 110,
      render: (v: string, c: LlmConfig) => visionTag(v, c.vision_note),
    },
    { title: "API Key", dataIndex: "api_key_masked", width: 140 },
    {
      title: "状态", dataIndex: "is_default", width: 90,
      render: (v: boolean) => (v ? <Tag color="gold">默认</Tag> : ""),
    },
    {
      title: "操作", width: 180,
      render: (_: any, c: LlmConfig) => (
        <Space>
          <Button size="small" onClick={() => openEdit(c)}>编辑</Button>
          <Popconfirm title="确定删除该配置？" onConfirm={async () => {
            await deleteLlmConfigApi(c.id); message.success("已删除"); load();
          }}>
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ].filter((c: any) => canEdit || c.title !== "操作");

  return (
    <Card
      title="大模型配置"
      extra={canEdit ? <Button type="primary" onClick={openCreate}>添加配置</Button> : null}
    >
      <Alert
        style={{ marginBottom: 16 }} type={canEdit ? "info" : "warning"} showIcon
        message={canEdit
          ? "使用 OpenAI 兼容接口（可填外部服务或内网网关），填入 Base URL 与 API Key 即可。可配置多套，设一个默认用于提问分析。"
          : "当前账号为管理员，对大模型配置只有查看权限。新增、修改、删除与连通测试请联系超级管理员操作。"}
      />
      <div ref={tableRef}>
        <ResizableTable
          rowKey="id" columns={columns} dataSource={configs} loading={loading}
          scroll={tableHeight ? { y: tableHeight } : undefined}
        />
      </div>

      <Modal
        title={editing ? "编辑配置" : "添加配置"} open={modalOpen}
        onCancel={() => setModalOpen(false)} width={640}
        footer={
          <Space>
            <Button onClick={() => setModalOpen(false)}>取消</Button>
            <Button onClick={doTest} loading={testing}>测试连通</Button>
            <Button type="primary" loading={saving} onClick={() => form.submit()}>{editing ? "保存" : "创建"}</Button>
          </Space>
        }
      >
        <Form form={form} layout="vertical" onFinish={save}>
          <Form.Item name="name" label="配置名称" rules={[{ required: true }]}>
            <Input placeholder="如：主力模型 / 备用模型" />
          </Form.Item>
          <Form.Item name="base_url" label="API Base URL" rules={[{ required: true }]}
            extra="如 https://api.deepseek.com/v1 或内网网关地址（OpenAI 兼容）">
            <Input />
          </Form.Item>
          <Form.Item name="api_key" label="API Key"
            extra={editing ? "留空表示不修改 Key" : undefined}
            rules={editing ? [] : [{ required: true, message: "请填写 API Key" }]}>
            <Input.Password placeholder={editing?.api_key_masked || "sk-..."} />
          </Form.Item>
          <Form.Item name="model" label="模型名称" rules={[{ required: true }]}
            extra="如 deepseek-chat、qwen-max、gpt-4o 等">
            <Input />
          </Form.Item>
          <Space size="large" wrap align="start">
            <Form.Item name="temperature" label="Temperature">
              <InputNumber min={0} max={2} step={0.1} style={{ width: 120 }} />
            </Form.Item>
            <Form.Item
              name="max_tokens" label="Max Tokens"
              extra="单次回答的输出上限（不是上下文窗口）。实际填多少要以该模型自己的 max output 为准，填超了上游会返回 400。"
            >
              <InputNumber min={512} max={1000000} step={512} style={{ width: 150 }} />
            </Form.Item>
            <Form.Item
              name="max_agent_rounds" label="Agent 最大轮数"
              extra="单轮提问最多做几次「调用模型 + 检索」。建议 12：多数提问 6~10 轮就收敛；跨模块、要顺调用链追的复杂提问可调到 20~30。成本随轮次近似平方增长（每轮都要重发历史，已做折叠），上限 50。"
            >
              <InputNumber min={3} max={50} style={{ width: 120 }} />
            </Form.Item>
            <Form.Item name="timeout" label="超时（秒）">
              <InputNumber min={10} max={600} style={{ width: 120 }} />
            </Form.Item>
          </Space>
          <div style={{ marginTop: -8, marginBottom: 16 }}>
            <Text type="secondary" style={{ fontSize: 13 }}>
              Agent 每轮会调用一次模型并执行工具，达到最大轮数后结束分析。
              轮数越多，后面的每一轮都要重发前面全部内容，token 消耗增长很快；
              连续几轮没有新信息时系统会提前收尾，不会空耗。
            </Text>
          </div>
          <Form.Item
            name="vision_support" label="视觉能力"
            extra="「测试连通」会用一张极小图片自动探测该模型能否读图；探测不准时可在这里手动覆盖。仅支持图片的模型才能分析截图提问。"
          >
            <Select
              style={{ width: 260 }}
              options={[
                { value: "unknown", label: "未探测 / 自动" },
                { value: "yes", label: "支持图片输入" },
                { value: "no", label: "仅文本（不支持图片）" },
              ]}
            />
          </Form.Item>
          <Form.Item name="is_default" label="设为默认配置" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>
    </Card>
  );
}
