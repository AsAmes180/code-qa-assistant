// 产品 / 项目管理页（管理员）：两层结构，产品行可展开看项目。
//
// 主要交互：产品增删改 → 项目增删改（SSH/HTTP 两种接入）→ SSH 公钥展示 → 测试连接 → 同步。
// 注意点：
// - 项目表单里 auth_token 是「新增必填、编辑留空即沿用」，不要把掩码值回填到输入框；
// - 同步是异步的（大仓库 clone 很慢），点完看列表里的状态与错误信息；
// - 改仓库地址后，下次同步会自动对齐镜像 origin（后端处理），这里不需要额外动作。

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Alert, Button, Card, Checkbox, Empty, Form, Input, Modal, Popconfirm, Space, Tag, Typography, message,
} from "antd";
import { PlusOutlined } from "@ant-design/icons";
import {
  createProductApi, createProjectApi, deleteProductApi, deleteProjectApi,
  Product, productsApi, Project, projectsApi, syncProjectApi, testConnectionApi,
  updateProductApi, updateProjectApi,
} from "../api";
import { useTableHeight } from "../useTableHeight";
import ResizableTable from "../ResizableTable";

const { Text, Paragraph } = Typography;

export default function AdminProducts() {
  const [products, setProducts] = useState<Product[]>([]);
  const [projectsMap, setProjectsMap] = useState<Record<number, Project[]>>({});
  const [loading, setLoading] = useState(true);
  const [productModal, setProductModal] = useState(false);
  const [editing, setEditing] = useState<Product | null>(null);
  const [projectModalFor, setProjectModalFor] = useState<Product | null>(null);
  const [editingProject, setEditingProject] = useState<Project | null>(null);
  const [sshKeyOf, setSshKeyOf] = useState<Project | null>(null);
  // 两个弹窗共用的提交中标记：antd 的 form.submit() 不会拦住第二次点击，
  // 保存接口慢（建项目要生成 SSH 密钥）时手快双击会创建出两条记录。
  const [saving, setSaving] = useState(false);
  // 展开的产品行；首次加载默认全部展开，之后保留用户的手动折叠状态
  const [expandedKeys, setExpandedKeys] = useState<number[]>([]);
  const [tableRef, tableHeight] = useTableHeight(96);
  const initedRef = useRef(false);
  const [pForm] = Form.useForm();
  const [prForm] = Form.useForm();
  const watchedGitUrl: string = Form.useWatch("git_url", prForm) || "";
  // 按输入地址实时判断接入方式：http(s):// 走用户名+令牌，其余按 SSH（git@host:path 或 ssh://）。
  // 表单据此切换显示的字段，避免用户填了用不上的东西。
  const modalIsHttp = /^https?:\/\//i.test(watchedGitUrl.trim());
  const modalIsSsh = !!watchedGitUrl.trim() && !modalIsHttp;

  // 加载产品或项目列表：先取产品，再并发取每个产品下的项目（projectsMap 按 product_id 索引）。
  // 首次加载后自动展开全部产品行（initedRef 保证只在首帧展开一次，之后尊重用户的折叠操作）。
  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await productsApi();
      setProducts(data);
      const results = await Promise.all(data.map((p) => projectsApi(p.id)));
      const map: Record<number, Project[]> = {};
      data.forEach((p, i) => (map[p.id] = results[i].data));
      setProjectsMap(map);
      if (!initedRef.current && data.length > 0) {
        initedRef.current = true;
        setExpandedKeys(data.map((p) => p.id));
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const saveProduct = async (values: any) => {
    if (saving) return;
    setSaving(true);
    try {
      if (editing) {
        await updateProduct(editing.id, values);
      } else {
        const { data } = await createProductApi(values);
        message.success("产品已创建，请继续在其下添加项目");
        // 新建的产品直接展开，方便接着加项目
        if (data?.id) setExpandedKeys((k) => [...k, data.id]);
      }
      setProductModal(false);
      pForm.resetFields();
      setEditing(null);
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setSaving(false);
    }
  };

  const updateProduct = async (id: number, values: any) => {
    await updateProductApi(id, values);
    message.success("产品已更新");
  };

  // 保存项目分新建与编辑两条路径：编辑时若 auth_token 为空则提交 clear_auth=false 表示「沿用原令牌」，
  // 只有用户主动点「清空凭据」才传 clear_auth=true。
  const saveProject = async (values: any) => {
    if (saving) return;
    const gitUrl: string = (values.git_url || "").trim();
    const isHttp = /^https?:\/\//i.test(gitUrl);
    const payload: any = {
      name: values.name,
      description: values.description || "",
      git_url: gitUrl,
      default_branch: values.default_branch || "main",
      language_hint: values.language_hint || "",
    };

    if (editingProject) {
      // 编辑：凭据字段留空 = 保持原值（不能传空串，否则会把已存用户名抹掉）
      if (isHttp) {
        if (values.auth_user) payload.auth_user = values.auth_user.trim();
        if (values.auth_token) payload.auth_token = values.auth_token;
        if (values.clear_auth) payload.clear_auth = true;
      }
      setSaving(true);
      try {
        await updateProjectApi(editingProject.id, payload);
        message.success("项目已更新。若修改了地址，请重新「测试连接」并同步");
        setProjectModalFor(null);
        setEditingProject(null);
        prForm.resetFields();
        load();
      } catch { /* 拦截器已提示 */ } finally {
        setSaving(false);
      }
      return;
    }

    if (!projectModalFor) return;
    if (isHttp) {
      payload.auth_user = values.auth_user || "";
      payload.auth_token = values.auth_token || "";
    }
    setSaving(true);
    try {
      const { data } = await createProjectApi(projectModalFor.id, payload);
      setProjectModalFor(null);
      prForm.resetFields();
      if (!isHttp) {
        message.success("项目已创建，请将 SSH 公钥配置到 Gitea 的 Deploy Keys（只读）");
        setSshKeyOf({ ...data, product_id: projectModalFor.id } as Project);
      } else {
        message.success("项目已创建，请点击「测试连接」验证，然后同步");
      }
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setSaving(false);
    }
  };

  // 测试连接与同步：结果直接 message 提示；同步还会刷新列表以更新状态列。
  const doTest = async (p: Project) => {
    message.loading({ content: "正在测试连接…", key: "test" + p.id });
    try {
      const { data } = await testConnectionApi(p.id);
      message[data.ok ? "success" : "error"]({ content: data.message, key: "test" + p.id, duration: 6 });
    } catch {
      // 没有这个 catch 时，接口抛错会让「正在测试连接…」永久挂在屏幕上
      // （loading toast 只有同 key 的后续调用才会关闭）
      message.error({ content: "测试连接失败，请检查地址与网络", key: "test" + p.id, duration: 6 });
    }
  };

  const doSync = async (p: Project) => {
    message.loading({ content: "正在同步仓库…", key: "sync" + p.id });
    try {
      const { data } = await syncProjectApi(p.id);
      message[data.ok ? "success" : "error"]({ content: data.message, key: "sync" + p.id, duration: 6 });
      load();
    } catch {
      message.error({ content: "同步失败", key: "sync" + p.id });
    }
  };

  const openAddProject = (p: Product) => {
    setEditingProject(null);
    prForm.resetFields();
    setProjectModalFor(p);
  };

  const openEditProject = (p: Project) => {
    setProjectModalFor(null);
    setEditingProject(p);
    // 先清空再回填：避免上一个项目残留的用户名/令牌串到当前项目
    prForm.resetFields();
    prForm.setFieldsValue({ ...p, auth_token: "" });
  };

  const productColumns = [
    { title: "产品名称", dataIndex: "name", width: 200 },
    { title: "描述", dataIndex: "description", ellipsis: true, render: (d: string) => d || <Text type="secondary">-</Text> },
    {
      title: "项目数", width: 90,
      render: (_: any, r: Product) => {
        const n = (projectsMap[r.id] || []).length;
        return n > 0 ? <Tag color="blue">{n}</Tag> : <Tag>0</Tag>;
      },
    },
    {
      title: "操作", width: 300,
      render: (_: any, r: Product) => (
        <Space>
          <Button size="small" type="primary" icon={<PlusOutlined />}
            onClick={() => openAddProject(r)}>添加项目</Button>
          <Button size="small" onClick={() => { setEditing(r); setProductModal(true); pForm.setFieldsValue(r); }}>编辑</Button>
          <Popconfirm title="确定删除该产品？（需先删除其下所有项目）" onConfirm={async () => {
            try { await deleteProductApi(r.id); message.success("已删除"); load(); } catch { /* 拦截器已提示 */ }
          }}>
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const projectColumns = [
    { title: "项目", dataIndex: "name", width: 140 },
    {
      title: "描述", dataIndex: "description", ellipsis: true,
      render: (d: string) => d || <Text type="secondary">-</Text>,
    },
    {
      title: "方式", width: 120,
      render: (_: any, r: Project) => (
        <Space size={4}>
          <Tag color={r.url_type === "ssh" ? "geekblue" : "cyan"}>
            {r.url_type === "ssh" ? "SSH" : "HTTP"}
          </Tag>
          {r.url_type === "http" && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {r.has_auth ? "已配置凭据" : "匿名"}
            </Text>
          )}
        </Space>
      ),
    },
    { title: "Git 地址", dataIndex: "git_url", ellipsis: true },
    { title: "默认分支", dataIndex: "default_branch", width: 100 },
    {
      title: "状态", dataIndex: "status", width: 110,
      render: (s: string) => (
        <Tag color={s === "ok" ? "success" : s === "error" ? "error" : "default"}>
          {s === "ok" ? "已同步" : s === "error" ? "异常" : "未同步"}
        </Tag>
      ),
    },
    {
      title: "最近同步", dataIndex: "last_synced_at", width: 150,
      render: (t: string) => (t ? new Date(t).toLocaleString("zh-CN") : "-"),
    },
    {
      title: "操作", width: 340,
      render: (_: any, r: Project) => (
        <Space size={4} wrap>
          <Button size="small" onClick={() => doTest(r)}>测试连接</Button>
          <Button size="small" type="primary" onClick={() => doSync(r)}>同步</Button>
          {r.url_type === "ssh" && (
            <Button size="small" onClick={() => setSshKeyOf(r)}>SSH 公钥</Button>
          )}
          <Button size="small" onClick={() => openEditProject(r)}>编辑</Button>
          <Popconfirm title="确定删除该项目？" onConfirm={async () => {
            await deleteProjectApi(r.id); message.success("已删除"); load();
          }}>
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <Card
      title="产品 / 项目管理"
      extra={<Button type="primary" icon={<PlusOutlined />}
        onClick={() => { setEditing(null); pForm.resetFields(); setProductModal(true); }}>添加产品</Button>}
    >
      <Alert
        style={{ marginBottom: 16 }} type="info" showIcon
        message="配置步骤"
        description={
          <ol style={{ margin: 0, paddingLeft: 20 }}>
            <li>添加产品 → 点击该行的「添加项目」（一个项目 = 一个 Git 仓库），填写地址：<b>SSH</b>（git@host:org/repo.git）或 <b>HTTP(S)</b>（http://host/org/repo.git）均可</li>
            <li>SSH 方式：复制系统生成的公钥到仓库【设置 → 部署密钥】，<b>不要勾选"可写"权限</b>；HTTP 方式：私有仓库填写用户名 + 访问令牌（令牌加密存储）</li>
            <li>点击"测试连接"验证 → 点击"同步"拉取代码与分支列表</li>
          </ol>
        }
      />

      <div ref={tableRef}>
      <ResizableTable
        rowKey="id"
        columns={productColumns}
        dataSource={products}
        loading={loading}
        pagination={false}
        scroll={tableHeight ? { y: tableHeight } : undefined}
        expandable={{
          expandedRowKeys: expandedKeys,
          onExpandedRowsChange: (keys) => setExpandedKeys(keys as number[]),
          expandedRowRender: (p: Product) => {
            const list = projectsMap[p.id] || [];
            return (
              <div style={{ padding: "4px 8px" }}>
                <div style={{
                  display: "flex", justifyContent: "space-between",
                  alignItems: "center", marginBottom: 8,
                }}>
                  <Text type="secondary">
                    「{p.name}」下的项目（Git 仓库），共 {list.length} 个
                  </Text>
                  <Button size="small" icon={<PlusOutlined />}
                    onClick={() => openAddProject(p)}>添加项目</Button>
                </div>
                {list.length === 0 ? (
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description="该产品下还没有项目，点右侧「添加项目」绑定一个 Gitea 仓库"
                    style={{ margin: "12px 0" }}
                  />
                ) : (
                  <ResizableTable
                    rowKey="id" columns={projectColumns} dataSource={list}
                    pagination={false} size="small"
                  />
                )}
              </div>
            );
          },
        }}
        locale={{ emptyText: (
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description="还没有产品，点右上角「添加产品」开始"
          />
        ) }}
      />
      </div>

      <Modal
        title={editing ? "编辑产品" : "添加产品"} open={productModal}
        onCancel={() => { setProductModal(false); setEditing(null); }}
        onOk={() => pForm.submit()} okText="保存" confirmLoading={saving}
      >
        <Form form={pForm} layout="vertical" onFinish={saveProduct}>
          <Form.Item name="name" label="产品名称" rules={[{ required: true }]}>
            <Input placeholder="如：XX 一体机" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={editingProject
          ? `编辑项目 - ${editingProject.name}`
          : `添加项目 - ${projectModalFor?.name || ""}`}
        open={!!projectModalFor || !!editingProject}
        onCancel={() => { setProjectModalFor(null); setEditingProject(null); }}
        onOk={() => prForm.submit()} okText={editingProject ? "保存" : "创建"}
        confirmLoading={saving}
        width={560}
      >
        <Form form={prForm} layout="vertical" onFinish={saveProject}>
          <Form.Item name="name" label="项目名称" rules={[{ required: true }]}
            extra="如：xxx-web（前端）、xxx-server（后端）">
            <Input />
          </Form.Item>
          <Form.Item name="description" label="描述"
            extra="一句话说明这个项目是做什么的（选填）">
            <Input.TextArea rows={2} placeholder="如：面向客服端的 Web 前端，React + AntD" />
          </Form.Item>
          <Form.Item
            name="git_url" label="Git 仓库地址" rules={[{ required: true, message: "请填写 Git 仓库地址" }]}
            extra={modalIsHttp
              ? "已识别为 HTTP(S) 方式，支持 Gitea / GitLab 等"
              : modalIsSsh
                ? "已识别为 SSH 方式，创建后需将公钥配置为只读 Deploy Key"
                : "支持 SSH：git@host:org/repo.git、ssh://...；或 HTTP(S)：http://host/org/repo.git"}
          >
            <Input placeholder="git@host:org/repo.git 或 http://host/org/repo.git" />
          </Form.Item>

          {modalIsHttp && (
            <>
              <Form.Item name="auth_user" label="用户名（私有仓库必填）"
                extra={editingProject
                  ? "已保存的用户名会回填；留空表示保持不变（清空凭据请用「清除凭据」）"
                  : "Gitea 的 Basic 认证需要「用户名 + 令牌/密码」；只填令牌时系统会退化为把令牌当用户名"}>
                <Input placeholder="如：deploy-bot；公开仓库可留空" autoComplete="off" />
              </Form.Item>
              <Form.Item
                name="auth_token" label="访问令牌 / 密码"
                extra={editingProject?.has_auth
                  ? "已配置过凭据：留空表示保持不变"
                  : "Gitea/GitLab 的个人访问令牌（PAT），加密存储、不会回显"}
              >
                <Input.Password placeholder="gitea PAT / token" autoComplete="new-password" />
              </Form.Item>
              {editingProject?.has_auth && (
                <Form.Item name="clear_auth" valuePropName="checked">
                  <Checkbox>清除已保存的凭据（改为匿名访问公开仓库）</Checkbox>
                </Form.Item>
              )}
            </>
          )}
          {modalIsSsh && (
            <Alert
              style={{ marginBottom: 16 }} type="info" showIcon
              message="SSH 方式：创建后系统会生成专用 ed25519 密钥对，请把公钥添加到仓库的 Deploy Keys（只读）"
            />
          )}

          <Form.Item name="default_branch" label="默认分支" initialValue="main">
            <Input />
          </Form.Item>
          <Form.Item name="language_hint" label="语言提示（可选）"
            extra="如：Vue/React/Java/Go，帮助分析更准确">
            <Input />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="SSH 公钥（配置到 Gitea Deploy Keys）"
        open={!!sshKeyOf} onCancel={() => setSshKeyOf(null)} footer={null} width={680}
      >
        <Alert
          type="warning" showIcon style={{ marginBottom: 12 }}
          message="请在 Gitea 仓库【设置 → 部署密钥】中添加以下公钥，务必不要勾选“允许写权限”，以保证仓库只读。"
        />
        <Paragraph copyable style={{ background: "#f6f8fa", padding: 12, borderRadius: 6, wordBreak: "break-all" }}>
          {sshKeyOf?.ssh_public_key}
        </Paragraph>
      </Modal>
    </Card>
  );
}
