// 登录页。三件与登录相关的小事都在这里：
//
// 1) 失败提示就地展示（请求传 skipErrorToast，避免再弹一个全局 toast）；
// 2) 从 ?reason=superseded / auth_kicked 进来时显示警示条——
//    被顶下线的情况下不再弹确认框，否则会形成「确认 → 弹 → 再确认」的死循环；
// 3) 登录成功后复位「已提示被顶下线」的标志，并软跳转到会话页。

import { useEffect, useRef, useState } from "react";
import { Alert, Button, Card, Form, Input, message } from "antd";
import { useNavigate, useSearchParams } from "react-router-dom";
import { errorMessage, getAccessToken, loginApi, setAccessToken } from "../api";

export default function Login() {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string>("");
  const [errorType, setErrorType] = useState<"error" | "warning">("error");
  const [form] = Form.useForm();
  const passwordRef = useRef<any>(null);
  const nav = useNavigate();
  const [sp] = useSearchParams();

  // 会话过期 / 被别处登录顶下线时，说明原因
  useEffect(() => {
    // 已经处于登录态（Cookie 仍有效）就不必再看登录页
    if (getAccessToken()) {
      nav("/ask", { replace: true });
      return;
    }
    if (sp.get("reason") === "superseded") {
      setErrorType("warning");
      setError("您的账号已在其他地方登录，本次登录已失效，请重新登录");
      return;
    }
    if (sessionStorage.getItem("auth_expired") === "1") {
      sessionStorage.removeItem("auth_expired");
      setErrorType("warning");
      setError("登录状态已失效，请重新登录");
    }
  }, []);

  // 登录：成功后保存用户信息、软跳转到会话页（带 ?next 时优先）；
  // 失败只在页面内提示，不弹全局 toast（skipErrorToast）。
  const onFinish = async (values: { username: string; password: string }) => {
    setLoading(true);
    setError("");
    try {
      const { data } = await loginApi(values.username.trim(), values.password);
      // 访问令牌只放内存；刷新令牌由服务端下发 HttpOnly Cookie，前端不接触
      setAccessToken(data.access_token);
      localStorage.setItem("user", JSON.stringify(data.user));
      // 登录唯一性：本次登录把该账号此前在别处的登录都顶下线了
      const kicked = Number(data.superseded_count || 0);
      if (kicked > 0) {
        message.info(`该账号此前有 ${kicked} 处登录，已按「单账号单会话」策略退出`);
      }
      nav("/ask");
    } catch (err) {
      setErrorType("error");
      setError(errorMessage(err, "登录失败，请稍后重试"));
      // 清空密码并聚焦，用户名保留，方便直接重试
      form.setFieldsValue({ password: "" });
      passwordRef.current?.focus?.();
    } finally {
      setLoading(false);
    }
  };

  return (
    <div style={{
      minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center",
      background: "linear-gradient(135deg, #1677ff15 0%, #f0f2f5 100%)",
    }}>
      <Card style={{ width: 380, boxShadow: "0 4px 24px rgba(0,0,0,0.08)" }}>
        <h2 style={{ textAlign: "center", marginBottom: 8 }}>代码逻辑问答助手</h2>
        <p style={{ textAlign: "center", color: "#999", marginBottom: 24 }}>
          选择产品提问，快速定位代码逻辑
        </p>

        {error && (
          <Alert
            type={errorType}
            message={error}
            showIcon
            closable
            onClose={() => setError("")}
            style={{ marginBottom: 16 }}
          />
        )}

        <Form form={form} onFinish={onFinish} layout="vertical" requiredMark={false}>
          <Form.Item name="username" label="用户名" rules={[{ required: true, message: "请输入用户名" }]}>
            <Input placeholder="用户名" autoFocus autoComplete="username" />
          </Form.Item>
          <Form.Item name="password" label="密码" rules={[{ required: true, message: "请输入密码" }]}>
            <Input.Password
              ref={passwordRef}
              placeholder="密码"
              autoComplete="current-password"
              onChange={() => error && setError("")}
            />
          </Form.Item>
          <Button type="primary" htmlType="submit" block loading={loading}>
            登录
          </Button>
        </Form>
      </Card>
    </div>
  );
}
