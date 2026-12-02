// 应用骨架：路由表 + 鉴权外壳 + 全局会话事件。
//
// 渲染层次（从外到内）：
//   App          全局：被顶下线确认框、20s 心跳、路由表
//   AuthBoot     冷启动：先用 HttpOnly Cookie 静默续期，期间整页 loading（避免闪登录页）
//   ProtectedLayout  鉴权：无令牌 → /login；未改初始密码 → 强制改密页；否则进 Shell
//   Shell        布局：侧栏 + Header + <Outlet />（**只挂载一次**，切菜单不重建、不刷新页面）
//
// 两条容易踩的约定：
// - 站内跳转一律用 useNavigate（软跳转）；用 window.location 会整页刷新，Shell 重建、
//   折叠状态丢失、正在跑的 SSE 也会断；
// - 业务页不要自己包 Guard/Shell，都在路由层统一处理了。

import { useEffect, useState } from "react";
import { Navigate, Outlet, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { Badge, Layout, Menu, Modal } from "antd";
import {
  AppstoreOutlined,
  AuditOutlined,
  BarChartOutlined,
  CommentOutlined,
  DatabaseOutlined,
  EditOutlined,
  ExperimentOutlined,
  FolderOpenOutlined,
  PieChartOutlined,
  RobotOutlined,
  SearchOutlined,
  ToolOutlined,
  SolutionOutlined,
  TeamOutlined,
} from "@ant-design/icons";
import Login from "./pages/Login";
import ProductsPage from "./pages/ProductsPage";
import ProfilePage from "./pages/ProfilePage";
import UsagePage from "./pages/UsagePage";
import AdminUsers from "./pages/AdminUsers";
import AdminProducts from "./pages/AdminProducts";
import AdminLlm from "./pages/AdminLlm";
import ForceChangePassword from "./pages/ForceChangePassword";
import ConversationsPage from "./pages/ConversationsPage";
import ConversationChat from "./pages/ConversationChat";
import AdminRequests from "./pages/AdminRequests";
import AdminQuestions from "./pages/AdminQuestions";
import AdminAuditLogs from "./pages/AdminAuditLogs";
import AdminSettings from "./pages/AdminSettings";
import AdminIndexing from "./pages/AdminIndexing";
import AdminQuality from "./pages/AdminQuality";
import AdminTestSets from "./pages/AdminTestSets";
import {
  bootstrapSession,
  currentUser,
  getAccessToken,
  heartbeatApi,
  logoutApi,
  pendingPermissionCountApi,
  setAccessToken,
  setSessionSupersededHandler,
} from "./api";

const { Sider, Content, Header } = Layout;

// 兼容旧引用（页面里 import { currentUser } from "../App"）
export { currentUser };

function Shell() {
  const [collapsed, setCollapsed] = useState(false);
  // 待审批权限申请数量（仅管理员拉取），有值时在菜单上显示角标
  const [pendingCount, setPendingCount] = useState(0);
  const user = currentUser();
  const loc = useLocation();
  const nav = useNavigate();
  const isAdmin = !!user && (user.role === "admin" || user.role === "super_admin");

  useEffect(() => {
    if (!isAdmin) return;
    pendingPermissionCountApi()
      .then(({ data }) => setPendingCount(data.count))
      .catch(() => undefined);
  }, [isAdmin, loc.pathname]);

  if (!user) return <Navigate to="/login" replace />;
  const items = [
    { key: "/conversations/new", icon: <EditOutlined />, label: "新会话" },
    { key: "/conversations", icon: <CommentOutlined />, label: "会话列表" },
    { key: "/products", icon: <AppstoreOutlined />, label: "产品列表" },
    { key: "/usage", icon: <PieChartOutlined />, label: "用量统计" },
    ...(isAdmin
      ? [
          { type: "group" as const, label: "管理", children: [
            { key: "/admin/users", icon: <TeamOutlined />, label: "用户管理" },
            {
              key: "/admin/requests", icon: <SolutionOutlined />,
              label: (
                <span>
                  权限审批
                  {pendingCount > 0 && (
                    <Badge count={pendingCount} size="small" style={{ marginLeft: 8 }} />
                  )}
                </span>
              ),
            },
            { key: "/admin/products", icon: <FolderOpenOutlined />, label: "产品/项目管理" },
            { key: "/admin/llm", icon: <RobotOutlined />, label: "大模型配置" },
            { key: "/admin/questions", icon: <SearchOutlined />, label: "全部问答" },
            { key: "/admin/quality", icon: <BarChartOutlined />, label: "质量报表" },
            { key: "/admin/testsets", icon: <ExperimentOutlined />, label: "测试集" },
            { key: "/admin/audit", icon: <AuditOutlined />, label: "审计日志" },
            { key: "/admin/indexing", icon: <DatabaseOutlined />, label: "语义索引" },
            { key: "/admin/settings", icon: <ToolOutlined />, label: "系统设置" },
          ]},
        ]
      : []),
  ];
  // 菜单高亮：不能只取路径第一段。「管理」组的 key 都是两段（如 /admin/users），
  // 取第一段得到 /admin，与任何菜单项都对不上，导致整组永远不高亮。
  // 改为在扁平化的菜单 key 里找「当前路径等于 key 或是 key 的子路径」的第一项；
  // 找不到（如 /profile）再退回第一段。注意 /conversations/new 必须排在 /conversations
  // 前面参与匹配，否则新会话会被高亮成「会话列表」。
  const flatKeys = items.flatMap((it) =>
    "children" in it && Array.isArray(it.children)
      ? it.children.map((c) => String(c.key))
      : [String(it.key)],
  );
  const selected =
    flatKeys.find((k) => loc.pathname === k || loc.pathname.startsWith(k + "/")) ??
    "/" + loc.pathname.split("/")[1];

  return (
    <Layout className="app-shell">
      <Sider
        className="app-sider"
        collapsible collapsed={collapsed} onCollapse={setCollapsed}
      >
        <div style={{ color: "#fff", textAlign: "center", padding: 16, fontWeight: 600 }}>
          {collapsed ? "QA" : "代码逻辑问答助手"}
        </div>
        {/* 用 router 跳转，不做整页刷新（菜单、侧栏折叠状态都保留） */}
        <Menu theme="dark" mode="inline" items={items} selectedKeys={[selected]}
          onClick={({ key }) => nav(key)} />
      </Sider>
      <Layout>
        <Header style={{
          background: "#fff", display: "flex", justifyContent: "flex-end",
          alignItems: "center", paddingInline: 24, flex: "0 0 auto",
        }}>
          <span style={{ marginRight: 16 }}>
            {user.username}
            <span style={{ color: "#999", marginLeft: 8, fontSize: 12 }}>
              {user.role === "super_admin" ? "超级管理员" : user.role === "admin" ? "管理员" : "用户"}
            </span>
          </span>
          <a onClick={() => nav("/profile")}>个人中心</a>
          <a style={{ marginLeft: 16 }} onClick={async () => {
            // 服务端吊销本次登录的整个令牌家族并清除 HttpOnly Cookie（幂等）
            await logoutApi().catch(() => undefined);
            setAccessToken(null);
            localStorage.removeItem("user");
            // 软跳转：路由切换会卸载业务页（SSE/定时器随 effect 清理），无需整页刷新
            nav("/login", { replace: true });
          }}>退出</a>
        </Header>
        <Content className="app-content"><Outlet /></Content>
      </Layout>
    </Layout>
  );
}

/**
 * 布局路由：Shell 只挂载一次，子页面通过 <Outlet /> 渲染。
 * 这样切换菜单时侧栏折叠状态、Header 都不会重建，也不会整页刷新。
 */
function ProtectedLayout({ onPasswordChanged }: { onPasswordChanged: () => void }) {
  // 访问令牌只在内存：刷新页面后由 <AuthBoot> 用 Cookie 续期后再进来
  if (!getAccessToken()) return <Navigate to="/login" replace />;
  const user = currentUser();
  if (!user) return <Navigate to="/login" replace />;
  // 初始/被重置的口令必须先改掉，改密成功前不进业务界面
  if (user.must_change_password) {
    return <ForceChangePassword user={user} onDone={onPasswordChanged} />;
  }
  return <Shell />;
}

/**
 * 冷启动引导：进任何页面前先用 HttpOnly Cookie 静默换一次访问令牌。
 * 期间显示整页加载，避免「先闪登录页再跳回来」的抖动。
 */
function AuthBoot({ children }: { children: React.ReactNode }) {
  const [ready, setReady] = useState(false);
  useEffect(() => {
    bootstrapSession().finally(() => setReady(true));
  }, []);
  if (!ready) {
    return (
      <div style={{
        height: "100vh", display: "flex", alignItems: "center",
        justifyContent: "center", color: "#999",
      }}>
        正在恢复登录状态…
      </div>
    );
  }
  return <>{children}</>;
}

export default function App() {
  // 账号在别处登录（登录唯一性）：弹一次确认框，确认后再回登录页
  const [kicked, setKicked] = useState(false);
  // 改密完成后 +1，触发布局重新判断 must_change_password（不需要整页刷新）
  const [pwdEpoch, setPwdEpoch] = useState(0);
  const nav = useNavigate();

  useEffect(() => {
    setSessionSupersededHandler(() => setKicked(true));
    return () => setSessionSupersededHandler(null);
  }, []);

  // 登录唯一性心跳：静置不操作时也能及时发现「已被别处登录顶下线」。
  // 后台标签页/被遮挡窗口的定时器会被浏览器节流，所以切回前台时补一次立即校验。
  useEffect(() => {
    const ping = () => {
      if (!getAccessToken() || document.visibilityState === "hidden") return;
      heartbeatApi().catch(() => undefined);
    };
    const timer = window.setInterval(ping, 20000);
    document.addEventListener("visibilitychange", ping);
    window.addEventListener("focus", ping);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", ping);
      window.removeEventListener("focus", ping);
    };
  }, []);

  const ackKicked = () => {
    setKicked(false);
    // 软跳转即可：路由切换会卸载业务页，SSE / 定时器随 effect 清理，不必整页刷新
    nav("/login?reason=superseded", { replace: true });
  };

  return (
    <>
      <AuthBoot>
        <Routes>
          <Route path="/login" element={<Login />} />
          {/* 单轮提问模式已下线：旧入口统一重定向到聊天式会话 */}
          <Route path="/ask" element={<Navigate to="/conversations/new" replace />} />
          <Route path="/questions/:id" element={<Navigate to="/conversations" replace />} />
          {/* 布局路由：Shell 只挂一次，子页面走 <Outlet />，切菜单不重建侧栏/不刷新页面 */}
          <Route
            element={
              <ProtectedLayout
                key={pwdEpoch}
                onPasswordChanged={() => setPwdEpoch((v) => v + 1)}
              />
            }
          >
            <Route path="/conversations" element={<ConversationsPage />} />
            <Route path="/conversations/new" element={<ConversationChat />} />
            <Route path="/conversations/:id" element={<ConversationChat />} />
            <Route path="/products" element={<ProductsPage />} />
            <Route path="/profile" element={<ProfilePage />} />
            <Route path="/usage" element={<UsagePage />} />
            <Route path="/admin/users" element={<AdminUsers />} />
            <Route path="/admin/products" element={<AdminProducts />} />
            <Route path="/admin/requests" element={<AdminRequests />} />
            <Route path="/admin/questions" element={<AdminQuestions />} />
            <Route path="/admin/audit" element={<AdminAuditLogs />} />
            <Route path="/admin/settings" element={<AdminSettings />} />
            <Route path="/admin/indexing" element={<AdminIndexing />} />
            <Route path="/admin/quality" element={<AdminQuality />} />
            <Route path="/admin/testsets" element={<AdminTestSets />} />
            <Route path="/admin/llm" element={<AdminLlm />} />
          </Route>
          <Route path="*" element={<Navigate to="/ask" replace />} />
        </Routes>
      </AuthBoot>
      <Modal
        open={kicked}
        title="您的账号已在其他地方登录"
        closable={false}
        maskClosable={false}
        keyboard={false}
        okText="知道了，去登录"
        cancelButtonProps={{ style: { display: "none" } }}
        onOk={ackKicked}
      >
        <p style={{ marginBottom: 8 }}>
          同一账号在同一时间只允许一处在线。本次登录状态已失效，请重新登录。
        </p>
        <p style={{ color: "#999", margin: 0 }}>
          如果不是本人操作，建议登录后立即修改密码。
        </p>
      </Modal>
    </>
  );
}
