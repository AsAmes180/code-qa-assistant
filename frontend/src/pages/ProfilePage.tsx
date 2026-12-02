// 个人中心：改密 + 登录设备管理（列出所有登录家族，可踢单个或退出其它全部）。
//
// 设备列表一行 = 一个 family_id（一次登录）；「当前设备」由后端按请求令牌判断。
// 改密成功后所有设备都会掉线（登录纪元变化），页面会提示重新登录。

import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button, Card, Form, Input, Popconfirm, Space, Tag, message } from "antd";
import {
  changePasswordApi,
  LoginSession,
  revokeOtherSessionsApi,
  revokeSessionApi,
  sessionsApi,
  setAccessToken,
} from "../api";
import ResizableTable from "../ResizableTable";

/**
 * 个人中心：改密 + 登录设备管理。
 *
 * 设备管理之所以有意义：刷新令牌即便被复制，也可能被「复用检测」发现并整族吊销；
 * 这里则提供主动止血手段——看到不认识的设备直接踢掉，立即失效。
 */
export default function ProfilePage() {
  const [loading, setLoading] = useState(false);
  const nav = useNavigate();
  const [form] = Form.useForm();
  const [sessions, setSessions] = useState<LoginSession[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);

  const loadSessions = useCallback(async () => {
    setSessionsLoading(true);
    try {
      const { data } = await sessionsApi();
      setSessions(data.items || []);
    } catch {
      /* 拦截器已提示 */
    } finally {
      setSessionsLoading(false);
    }
  }, []);

  useEffect(() => {
    loadSessions();
  }, [loadSessions]);

  // 改密：成功后所有设备都会掉线（登录纪元变更），因此这里直接清理本地凭证并回登录页。
  const onFinish = async (values: any) => {
    if (values.new_password !== values.confirm) {
      message.error("两次输入的新密码不一致");
      return;
    }
    setLoading(true);
    try {
      const { data } = await changePasswordApi(values.old_password, values.new_password);
      // 改密后其他设备全部掉线；当前这台会拿到新访问令牌与新 Cookie
      if (data?.access_token) setAccessToken(data.access_token);
      if (data?.user) localStorage.setItem("user", JSON.stringify(data.user));
      message.success("密码修改成功，其他设备已退出登录");
      form.resetFields();
      loadSessions();
    } catch {
      /* 拦截器已提示 */
    } finally {
      setLoading(false);
    }
  };

  // 踢掉一台设备：吊销对应登录家族；如果踢的是自己当前设备，需要连带清理本地状态。
  const kick = async (row: LoginSession) => {
    try {
      await revokeSessionApi(row.family_id);
      if (row.current) {
        // 踢掉的是自己：Cookie 已被服务端清除，直接回登录页（软跳转，不刷新整页）
        message.success("已退出当前会话");
        setAccessToken(null);
        localStorage.removeItem("user");
        nav("/login", { replace: true });
        return;
      }
      message.success("已退出该设备");
      loadSessions();
    } catch {
      /* 拦截器已提示 */
    }
  };

  return (
    <Space direction="vertical" size={16} style={{ display: "flex" }}>
      <Card title="个人中心 - 修改密码" style={{ maxWidth: 480 }}>
        <Form form={form} layout="vertical" onFinish={onFinish}>
          <Form.Item name="old_password" label="原密码" rules={[{ required: true }]}>
            <Input.Password />
          </Form.Item>
          <Form.Item name="new_password" label="新密码" rules={[{ required: true, min: 6, message: "至少 6 位" }]}>
            <Input.Password />
          </Form.Item>
          <Form.Item name="confirm" label="确认新密码" rules={[{ required: true }]}>
            <Input.Password />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={loading}>修改密码</Button>
        </Form>
      </Card>

      <Card
        title="登录设备"
        style={{ maxWidth: 820 }}
        extra={
          <Space>
            <Button size="small" onClick={loadSessions} loading={sessionsLoading}>刷新</Button>
            <Popconfirm
              title="退出其他所有设备？"
              description="保留当前这台，其余设备需重新登录。"
              onConfirm={async () => {
                const { data } = await revokeOtherSessionsApi();
                message.success(`已退出 ${data.revoked} 个会话`);
                loadSessions();
              }}
            >
              <Button size="small" danger>退出其他设备</Button>
            </Popconfirm>
          </Space>
        }
      >
        <ResizableTable<LoginSession>
          rowKey="family_id"
          size="small"
          loading={sessionsLoading}
          dataSource={sessions}
          pagination={false}
          locale={{ emptyText: "暂无其他登录设备" }}
          columns={[
            {
              title: "设备",
              dataIndex: "device",
              render: (v: string, row) => (
                <Space size={6}>
                  <span>{v}</span>
                  {row.current && <Tag color="green">当前设备</Tag>}
                </Space>
              ),
            },
            {
              title: "登录时间",
              dataIndex: "created_at",
              width: 180,
              render: (v: string) => new Date(v).toLocaleString(),
            },
            {
              title: "有效期至",
              dataIndex: "expires_at",
              width: 180,
              render: (v: string) => new Date(v).toLocaleString(),
            },
            {
              title: "操作",
              width: 110,
              render: (_: unknown, row) => (
                <Popconfirm
                  title="退出该设备？"
                  description="该设备上的登录状态会立即失效。"
                  onConfirm={() => kick(row)}
                >
                  <Button size="small" type="link" danger>退出</Button>
                </Popconfirm>
              ),
            },
          ]}
        />
        <div style={{ color: "#999", fontSize: 12, marginTop: 8 }}>
          刷新令牌以 HttpOnly Cookie 保存，页面脚本读不到；同一浏览器只算一台设备。
          若看到不认识的设备，直接退出并立即修改密码。
        </div>
      </Card>
    </Space>
  );
}
