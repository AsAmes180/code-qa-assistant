// 用户管理页：建号、启停、重置口令、产品授权；超管还能授予/回收管理员角色。
//
// 安全边界（后端强校验，前端只是同步展示）：
// - 只有 super_admin 看得到「角色」相关操作；
// - 重置口令后该账号会被标记为「首次登录需改密」，并在下次登录时强制改。

import { useCallback, useEffect, useState } from "react";
import {
  Button, Card, Form, Input, Modal, Popconfirm, Select, Space, Tag, message,
} from "antd";
import { AppstoreOutlined } from "@ant-design/icons";
import {
  Product, User, createUserApi, grantProductApi, patchUserApi, productsApi,
  revokeProductApi, userProductsApi, usersApi,
} from "../api";
import { currentUser } from "../App";
import { useTableHeight } from "../useTableHeight";
import ResizableTable from "../ResizableTable";

const roleTag = (role: string) => {
  const map: Record<string, { color: string; text: string }> = {
    super_admin: { color: "purple", text: "超级管理员" },
    admin: { color: "geekblue", text: "管理员" },
    user: { color: "default", text: "用户" },
  };
  const v = map[role] || { color: "default", text: role };
  return <Tag color={v.color}>{v.text}</Tag>;
};

export default function AdminUsers() {
  const me = currentUser();
  const isSuper = me?.role === "super_admin";
  const [users, setUsers] = useState<(User & { product_count?: number })[]>([]);
  const [products, setProducts] = useState<Product[]>([]);
  const [loading, setLoading] = useState(true);
  const [createOpen, setCreateOpen] = useState(false);
  const [grantUser, setGrantUser] = useState<User | null>(null);
  const [granted, setGranted] = useState<Product[]>([]);
  const [createForm] = Form.useForm();
  const [tableRef, tableHeight] = useTableHeight();
  // 重置口令弹窗：用 Input.Password 而不是 window.prompt——
  // prompt 是明文单行输入，投屏/录屏时临时口令会被旁人看到。
  const [resetUser, setResetUser] = useState<User | null>(null);
  const [resetPwd, setResetPwd] = useState("");
  const [saving, setSaving] = useState(false);
  // 授权弹窗里正在请求的产品 id：防止连点同一产品发出两次授权
  const [grantBusy, setGrantBusy] = useState<number | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [u, p] = await Promise.all([usersApi(), productsApi()]);
      setUsers(u.data);
      setProducts(p.data);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const openGrant = async (user: User) => {
    setGrantUser(user);
    try {
      const { data } = await userProductsApi(user.id);
      setGranted(data);
    } catch {
      setGranted([]);
    }
  };

  // 产品授权：grantedIds 用于把已授权的产品在弹窗里标记为「已授予」，避免重复点。
  const doGrant = async (productId: number) => {
    if (!grantUser || grantBusy !== null) return;
    setGrantBusy(productId);
    try {
      await grantProductApi(grantUser.id, productId);
      const { data } = await userProductsApi(grantUser.id);
      setGranted(data);
      message.success("已授权");
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setGrantBusy(null);
    }
  };

  const doRevoke = async (productId: number) => {
    if (!grantUser || grantBusy !== null) return;
    setGrantBusy(productId);
    try {
      await revokeProductApi(grantUser.id, productId);
      const { data } = await userProductsApi(grantUser.id);
      setGranted(data);
      message.success("已取消授权");
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setGrantBusy(null);
    }
  };

  const onCreate = async (values: any) => {
    setSaving(true);
    try {
      await createUserApi(values);
      message.success("用户已创建，首次登录需自行修改初始密码");
      setCreateOpen(false);
      createForm.resetFields();
      load();
    } catch { /* 拦截器已提示 */ } finally {
      setSaving(false);
    }
  };

  const toggleActive = async (u: User) => {
    try {
      await patchUserApi(u.id, { is_active: !u.is_active });
      load();
    } catch { /* 拦截器已提示 */ }
  };

  // 重置口令：设置临时口令并标记 must_change_password，用户下次登录会被强制改密。
  const submitReset = async () => {
    if (!resetUser) return;
    if (resetPwd.length < 6) { message.error("密码至少 6 位"); return; }
    setSaving(true);
    try {
      await patchUserApi(resetUser.id, { new_password: resetPwd });
      message.success("密码已重置，该用户下次登录需自行修改密码");
      setResetUser(null);
      setResetPwd("");
    } catch { /* 拦截器已提示 */ } finally {
      setSaving(false);
    }
  };

  // 授予/回收管理员：仅超管可操作。回收时后端会同时收紧该账号的可视范围。
  const toggleAdmin = async (u: User) => {
    const target = u.role === "admin" ? "user" : "admin";
    try {
      await patchUserApi(u.id, { role: target });
      message.success(target === "admin" ? "已设为管理员" : "已取消管理员角色");
      load();
    } catch { /* 拦截器已提示 */ }
  };

  const columns = [
    { title: "ID", dataIndex: "id", width: 60 },
    { title: "用户名", dataIndex: "username", width: 140 },
    { title: "角色", dataIndex: "role", width: 120, render: roleTag },
    {
      title: "状态", dataIndex: "is_active", width: 90,
      render: (v: boolean) => (v ? <Tag color="green">启用</Tag> : <Tag color="red">禁用</Tag>),
    },
    { title: "已授权产品数", dataIndex: "product_count", width: 120 },
    {
      title: "操作", width: 380,
      render: (_: any, u: User) => (
        <Space>
          <Button size="small" icon={<AppstoreOutlined />} onClick={() => openGrant(u)}>
            产品授权
          </Button>
          {/* 超管口令只有超管能重置（后端同口径校验）；也不提供「重置自己」，
              改自己的口令走「个人中心」，不必触发强制改密 */}
          {(u.role !== "super_admin" || isSuper) && u.id !== me?.id && (
            <Button size="small" onClick={() => { setResetUser(u); setResetPwd(""); }}>
              重置密码
            </Button>
          )}
          {u.role !== "super_admin" && (
            <>
              <Popconfirm title={`确定${u.is_active ? "禁用" : "启用"} ${u.username}？`} onConfirm={() => toggleActive(u)}>
                <Button size="small" danger={u.is_active}>{u.is_active ? "禁用" : "启用"}</Button>
              </Popconfirm>
              {isSuper && u.id !== me?.id && (
                <Popconfirm
                  title={`确定${u.role === "admin" ? "取消" : "授予"} ${u.username} 的管理员角色？`}
                  onConfirm={() => toggleAdmin(u)}
                >
                  <Button size="small" type={u.role === "admin" ? "default" : "primary"}>
                    {u.role === "admin" ? "取消管理员" : "设为管理员"}
                  </Button>
                </Popconfirm>
              )}
            </>
          )}
        </Space>
      ),
    },
  ];

  const grantedIds = new Set(granted.map((p) => p.id));

  return (
    <Card
      title="用户管理"
      extra={<Button type="primary" onClick={() => setCreateOpen(true)}>创建用户</Button>}
    >
      <div ref={tableRef}>
        <ResizableTable
          rowKey="id" columns={columns} dataSource={users} loading={loading}
          scroll={tableHeight ? { y: tableHeight } : undefined}
        />
      </div>

      <Modal
        title="创建用户" open={createOpen} onCancel={() => setCreateOpen(false)}
        onOk={() => createForm.submit()} okText="创建" confirmLoading={saving}
      >
        <Form form={createForm} layout="vertical" onFinish={onCreate}>
          <Form.Item name="username" label="用户名" rules={[{ required: true, min: 2 }]}>
            <Input />
          </Form.Item>
          <Form.Item name="password" label="初始密码" rules={[{ required: true, min: 6 }]}>
            <Input.Password />
          </Form.Item>
          <Form.Item name="role" label="角色" initialValue="user">
            <Select
              options={[
                { value: "user", label: "普通用户" },
                ...(isSuper ? [{ value: "admin", label: "管理员" }] : []),
              ]}
            />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`重置密码 - ${resetUser?.username || ""}`}
        open={!!resetUser}
        onCancel={() => { setResetUser(null); setResetPwd(""); }}
        onOk={submitReset}
        okText="重置"
        confirmLoading={saving}
        destroyOnClose
      >
        <p style={{ color: "#999" }}>
          设置一个临时口令（至少 6 位）。该用户下次登录会被强制修改，同时其已登录会话全部失效。
        </p>
        <Input.Password
          value={resetPwd}
          onChange={(e) => setResetPwd(e.target.value)}
          placeholder="临时口令"
          autoComplete="new-password"
          onPressEnter={submitReset}
        />
      </Modal>

      <Modal
        title={`产品授权 - ${grantUser?.username || ""}`}
        open={!!grantUser} onCancel={() => setGrantUser(null)} footer={null} width={560}
      >
        <p style={{ color: "#999" }}>点击产品名称授权 / 取消授权：</p>
        <Space wrap>
          {products.map((p) => (
            <Button
              key={p.id}
              type={grantedIds.has(p.id) ? "primary" : "default"}
              loading={grantBusy === p.id}
              disabled={grantBusy !== null && grantBusy !== p.id}
              onClick={() => (grantedIds.has(p.id) ? doRevoke(p.id) : doGrant(p.id))}
            >
              {p.name}{grantedIds.has(p.id) ? " ✓" : ""}
            </Button>
          ))}
        </Space>
      </Modal>
    </Card>
  );
}
