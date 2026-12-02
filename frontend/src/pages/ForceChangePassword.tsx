// 强制改密页：must_change_password 的账号进业务页面前会被这里拦住（见 App 的 ProtectedLayout）。
//
// 刻意不渲染侧边菜单：在改完密之前，用户除了改密和退出没有别的可做。
// 改密成功通过 onDone 回调让外层 +1 重建路由（不整页刷新）。

import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Alert, Button, Card, Form, Input, message } from "antd";
import { changePasswordApi, logoutApi, setAccessToken, User } from "../api";

/**
 * 首次登录强制改密页：不渲染侧边菜单，只留改密表单 + 退出。
 * 口令由部署者/管理员设定，必须由本人换成只有自己知道的新口令。
 */
// 改密成功后调用 onDone：外层把路由 key +1 重建，ProtectedLayout 重新读到
// must_change_password=false，于是进入业务界面（无需整页刷新）。
export default function ForceChangePassword({
  user, onDone,
}: {
  user: User;
  onDone: () => void;
}) {
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm();
  const nav = useNavigate();

  const onFinish = async (values: any) => {
    if (values.new_password !== values.confirm) {
      message.error("两次输入的新密码不一致");
      return;
    }
    setLoading(true);
    try {
      const { data } = await changePasswordApi(values.old_password, values.new_password);
      // 改密会把其他设备全部踢下线，但当前这台会拿到新的访问令牌与 Cookie
      if (data?.access_token) setAccessToken(data.access_token);
      const next = { ...user, must_change_password: false };
      localStorage.setItem("user", JSON.stringify(next));
      message.success("密码已更新");
      onDone();
    } catch { /* 拦截器已提示 */ } finally { setLoading(false); }
  };

  return (
    <div style={{
      minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center",
      background: "linear-gradient(135deg, #1677ff15 0%, #f0f2f5 100%)",
    }}>
      <Card style={{ width: 420, boxShadow: "0 4px 24px rgba(0,0,0,0.08)" }}>
        <h2 style={{ marginBottom: 8 }}>请先修改初始密码</h2>
        <Alert
          type="warning" showIcon style={{ marginBottom: 20 }}
          message="当前账号使用的是初始/临时密码"
          description="为保障账号安全，修改后才能进入系统。新密码至少 6 位，且不能与原密码相同。"
        />
        <Form form={form} layout="vertical" onFinish={onFinish} requiredMark={false}>
          <Form.Item name="old_password" label="当前密码"
            rules={[{ required: true, message: "请输入当前密码" }]}>
            <Input.Password autoFocus autoComplete="current-password" />
          </Form.Item>
          <Form.Item name="new_password" label="新密码"
            rules={[{ required: true, min: 6, message: "至少 6 位" }]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item name="confirm" label="确认新密码"
            rules={[{ required: true, message: "请再次输入新密码" }]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Button type="primary" htmlType="submit" block loading={loading}>
            修改并进入系统
          </Button>
          <Button type="link" block style={{ marginTop: 8 }} onClick={async () => {
            await logoutApi().catch(() => undefined);
            setAccessToken(null);
            localStorage.removeItem("user");
            nav("/login", { replace: true });
          }}>
            退出登录
          </Button>
        </Form>
      </Card>
    </div>
  );
}
