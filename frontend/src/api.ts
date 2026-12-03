// 前端 API 层：axios 实例 + 会话/凭证策略 + 全部接口封装 + 公共类型。
//
// 文件结构（按行号顺序）：
//   凭证与续期      accessToken 内存变量、refreshOnce、401 拦截器、被顶下线处理
//   类型            User / Project / Question / Conversation / AdminSettingsData …
//   API 封装        xxxApi()：一律返回 axios 响应，页面自己取 data
//
// 三条约定，新增接口时请遵守：
// 1) 不要自己 new axios：统一用本文件的 api 实例，否则拿不到 Authorization 与统一错误提示；
// 2) 不要读 localStorage.token：访问令牌只在内存（见上方「凭证策略」），刷新页面靠 Cookie 续期；
// 3) 需要就地展示错误的请求传 { skipErrorToast: true }，避免拦截器弹全局 toast 后又弹一次。

import axios from "axios";
import { message } from "antd";

export const api = axios.create({ baseURL: "/api", withCredentials: true });

/**
 * 凭证策略（安全加固后）：
 * - 刷新令牌由后端写入 HttpOnly + SameSite=Strict Cookie，JS 完全读不到，
 *   因此不会出现在 localStorage 里（XSS 也偷不走长效凭证）；
 * - 访问令牌（30 分钟）只放内存变量，刷新页面即丢，靠 Cookie 静默续期重新拿；
 * - localStorage 只保留「用户信息」这类非敏感展示数据。
 * 副作用：任何「读 localStorage.token」的老写法都必须改成本文件的 getAccessToken()。
 */
let accessToken: string | null = null;
let bootstrapping: Promise<User | null> | null = null;

/** 是否已经就「账号在别处登录」弹过提示（避免多个并发请求弹多次） */
let supersededNotified = false;
let onSuperseded: (() => void) | null = null;

export function getAccessToken(): string | null {
  return accessToken;
}

export function setAccessToken(token: string | null): void {
  accessToken = token;
}

/** App 层注册「被顶下线」的展示逻辑（弹确认框）；未注册时直接跳登录页 */
export function setSessionSupersededHandler(fn: (() => void) | null): void {
  onSuperseded = fn;
}

/** 登录成功后复位提示标志，让下一次被顶下线仍能提示 */
export function resetSessionSuperseded(): void {
  supersededNotified = false;
}

/** 是否为「账号已在别处登录」导致的 401（后端 detail.code） */
/** 从 axios 风格的错误对象里取后端的 detail（类型未知，逐层收窄） */
function errorDetail(err: unknown): unknown {
  const e = err as { response?: { data?: { detail?: unknown } } } | undefined;
  return e?.response?.data?.detail;
}

function errorStatus(err: unknown): number | undefined {
  const e = err as { response?: { status?: number } } | undefined;
  return e?.response?.status;
}

export function isSessionSupersededError(err: unknown): boolean {
  const detail = errorDetail(err) as { code?: string } | undefined;
  return (
    !!detail && typeof detail === "object" && !Array.isArray(detail) &&
    detail.code === "session_superseded"
  );
}

/**
 * 账号在别处登录（单会话策略）：本地凭证立即作废，交给 App 弹一次确认框。
 * 不在这里跳转 —— 让用户看完提示再点「知道了」，避免提示被刷新吞掉。
 * 注意：已经在登录页时（被踢后回登录页、或冷启动续期被拒）不再弹框，
 * 否则登录页每次加载都会再弹一次，形成「确认 → 弹 → 再确认」的死循环；
 * 此时提示职责由登录页上的警示 Alert（?reason=superseded）承担。
 */
function notifySessionSuperseded(): void {
  accessToken = null;
  localStorage.removeItem("user");
  if (supersededNotified) return;
  if (window.location.pathname === "/login") return;
  supersededNotified = true;
  if (onSuperseded) onSuperseded();
  else forceLogout("superseded");
}

/** 清凭证并回登录页（会话失效 / 续期失败共用） */
function forceLogout(reason: "expired" | "superseded" = "expired") {
  accessToken = null;
  localStorage.removeItem("user");
  localStorage.removeItem("token");
  localStorage.removeItem("refresh_token");
  // 被顶下线时先等用户确认，别抢在确认框前面把页面跳走
  if (reason === "expired" && supersededNotified) return;
  if (window.location.pathname !== "/login") {
    sessionStorage.setItem(
      reason === "superseded" ? "auth_kicked" : "auth_expired", "1",
    );
    window.location.href = "/login";
  }
}

/**
 * 用 Cookie 里的刷新令牌换新访问令牌；并发调用只发一次请求。
 * 页面加载时用它「无感恢复登录态」，401 拦截器也复用同一个入口。
 */
function refreshOnce(): Promise<User | null> {
  bootstrapping =
    bootstrapping ||
    axios
      // 不带任何 body：刷新令牌在 HttpOnly Cookie 里，浏览器自动携带
      .post("/api/auth/refresh", null, { withCredentials: true })
      .then(({ data }) => {
        accessToken = data.access_token as string;
        localStorage.setItem("user", JSON.stringify(data.user));
        return data.user as User;
      })
      .catch((err) => {
        accessToken = null;
        localStorage.removeItem("user");
        // 续期被拒的原因若是「账号在别处登录」，要让用户看到明确提示
        if (isSessionSupersededError(err)) notifySessionSuperseded();
        return null;
      })
      .finally(() => {
        bootstrapping = null;
      });
  return bootstrapping;
}

/** 冷启动：内存里没有访问令牌时才去续期（有就直接用） */
export function bootstrapSession(): Promise<User | null> {
  if (accessToken) return Promise.resolve(currentUser());
  return refreshOnce();
}

api.interceptors.request.use((config) => {
  if (accessToken) config.headers.Authorization = `Bearer ${accessToken}`;
  return config;
});

// 响应拦截器：把四种情况分开处理——网络不通、登录接口 401（就地提示）、
// 被顶下线 401（session_superseded，不再尝试续期）、普通 401（静默续期一次后重放请求）。
// 所有分支都尽量给出「人能看懂」的中文，detail 可能是字符串/数组/对象三种形态。
api.interceptors.response.use(
  (resp) => resp,
  (err) => {
    const status = errorStatus(err);
    const url: string = err.config?.url ?? "";
    const isLoginRequest = url.includes("/auth/login");
    const detail = errorDetail(err);

    // FastAPI 的 422 校验错误 detail 是数组，取第一条的 msg；
    // 业务错误（如登录唯一性命中）detail 是 {code, message} 对象。
    let msg = "";
    let code: string | undefined;
    if (typeof detail === "string") {
      msg = detail;
    } else if (Array.isArray(detail) && detail.length > 0) {
      msg = detail[0]?.msg ?? "";
    } else if (detail && typeof detail === "object") {
      // detail 已由 errorDetail 收窄为 unknown，这里再按业务错误形状取字段
      const obj = detail as { code?: string; message?: string };
      code = obj.code;
      msg = obj.message ?? "";
    }

    if (!err.response) {
      // 断网 / 后端没起 / 代理没通
      if (!err.config?.skipErrorToast) {
        message.error("无法连接服务器，请确认后端服务已启动");
      }
    } else if (status === 401 && isLoginRequest) {
      // 登录失败：由登录页就地展示（skipErrorToast），避免消息出现在页面别处
      if (!err.config?.skipErrorToast) message.error(msg || "用户名或密码错误");
    } else if (status === 401 && code === "session_superseded") {
      // 账号已在别处登录：不再尝试静默续期（续期同样会被拒），直接提示
      notifySessionSuperseded();
      return Promise.reject(err);
    } else if (status === 401) {
      // 其他 401：先用 Cookie 里的刷新令牌静默续期一次；失败才回登录页。
      // 是否「有刷新令牌」由服务端判断（Cookie 是 HttpOnly 的，前端看不见），
      // 所以这里无条件尝试一次，代价是多一个 401 往返。
      const cfg = err.config || {};
      const url: string = cfg.url ?? "";
      if (!cfg._retry && !url.includes("/auth/refresh") && !url.includes("/auth/login")) {
        cfg._retry = true;
        return refreshOnce()
          .then((user) => {
            if (!user) {
              forceLogout();
              return Promise.reject(err);
            }
            cfg.headers = { ...(cfg.headers || {}), Authorization: `Bearer ${accessToken}` };
            return api.request(cfg);
          })
          .catch(() => {
            forceLogout();
            return Promise.reject(err);
          });
      }
      forceLogout();
      return Promise.reject(err);
    } else {
      if (!msg) {
        if (status === 403) msg = "没有权限执行该操作";
        else if (status === 404) msg = "请求的资源不存在";
        else if (status && status >= 500) msg = "服务端内部错误，请查看后端日志";
        else msg = "请求失败";
      }
      if (!err.config?.skipErrorToast) message.error(msg);
    }
    return Promise.reject(err);
  }
);

// ---------- 类型 ----------
export interface User {
  id: number;
  username: string;
  role: "super_admin" | "admin" | "user";
  is_active: boolean;
  must_change_password?: boolean;
}

/** 本地缓存的用户信息（仅用于界面展示，不构成任何鉴权依据） */
export function currentUser(): User | null {
  try {
    const raw = localStorage.getItem("user");
    return raw ? (JSON.parse(raw) as User) : null;
  } catch {
    return null;
  }
}

export interface Product {
  id: number;
  name: string;
  description: string;
  has_permission?: boolean;
  project_count?: number;
}

export interface Project {
  id: number;
  product_id: number;
  name: string;
  description: string;
  git_url: string;
  url_type: "ssh" | "http";
  default_branch: string;
  language_hint: string;
  ssh_public_key: string;
  // HTTP 仓库的认证用户名（非敏感，用于编辑回填；令牌永远不会回显）
  auth_user: string;
  has_auth: boolean;
  status: string;
  last_error: string;
  last_synced_at: string | null;
}

export interface Branch {
  id: number;
  name: string;
  head_commit: string;
  is_default: boolean;
}

export interface CodeLocation {
  file: string;
  line_start: number;
  line_end: number;
  snippet: string;
  explanation: string;
  // 幻觉治理：该 文件:行号 是否已在冻结工作副本中回查存在
  verified?: boolean | null;
}

export interface Answer {
  answer_type?: "issue" | "question" | "chat";
  summary: string;
  reasons: string[];
  code_locations: CodeLocation[];
  conditions: string;
  uncertainties: string[];
  // 置信度（幻觉治理）：high / medium / low，旧数据可能为空
  confidence?: string;
  citation_check?: { checked: number; verified: number } | null;
}

export interface Question {
  id: number;
  product_id: number;
  project_id: number;
  branch: string;
  base_commit: string;
  conversation_id?: number | null;
  seq?: number;
  content: string;
  // 本轮提问附带的截图（仅当前轮传给模型，历史轮次只用于回看）
  attachments?: Attachment[];
  // 本轮实际使用的模型配置 / 模型名 / 思考程度（留痕，旧数据为空）
  llm_config_id?: number | null;
  model_name?: string;
  thinking?: string;
  status: "queued" | "running" | "done" | "failed";
  answer: Answer | null;
  progress?: ProgressEvent[];
  error: string;
  tokens_used: number;
  // 用量拆分：prompt=输入（历史重发的部分）/ completion=输出（含思考）。
  // 纯计数口径，不含任何厂商缓存折扣。总量恒为两者之和。
  prompt_tokens?: number;
  completion_tokens?: number;
  rounds_used: number;
  // 本次实际允许的最大检索轮数：rounds_used >= round_limit 说明结论被轮数截断
  round_limit?: number;
  // normal=用户提问 / test=测试集跑批生成的提问
  source?: "normal" | "test";
  created_at: string;
  finished_at: string | null;
  product_name: string;
  project_name: string;
  username: string;
}

export interface LlmConfig {
  id: number;
  name: string;
  base_url: string;
  model: string;
  temperature: number;
  max_tokens: number;
  max_agent_rounds: number;
  timeout: number;
  is_default: boolean;
  api_key_masked?: string;
  // 视觉（多模态）能力：unknown=未探测 / yes=支持图片输入 / no=仅文本
  vision_support?: "unknown" | "yes" | "no";
  vision_note?: string;
}

/** 新增/编辑/连通测试共用的 LLM 配置表单值（后端 LlmConfigIn 的镜像） */
export interface LlmConfigInput {
  name: string;
  base_url: string;
  model: string;
  api_key?: string;
  temperature?: number;
  max_tokens?: number;
  max_agent_rounds?: number;
  timeout?: number;
  is_default?: boolean;
  vision_support?: "unknown" | "yes" | "no" | null;
}

/** 用户 PATCH 的三种字段（后端 UserPatchIn 的镜像） */
export interface UserPatch {
  is_active?: boolean;
  role?: "super_admin" | "admin" | "user";
  new_password?: string;
}

/** 当前默认模型的能力（普通用户可读，用于提问页提示能否发截图） */
export interface ModelCapability {
  configured: boolean;
  model: string;
  vision_support: "unknown" | "yes" | "no";
}

// 模型连通测试结果（含视觉能力探测结论）
export interface TestResult {
  ok: boolean;
  message: string;
  vision?: "unknown" | "yes" | "no";
  vision_note?: string;
}

// ---------- 错误信息提取（供页面就地展示，不依赖全局 toast） ----------
export function errorMessage(err: unknown, fallback = "请求失败"): string {
  const status = errorStatus(err);
  const detail = errorDetail(err);
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail) && (detail[0] as { msg?: string })?.msg) {
    return (detail[0] as { msg: string }).msg;
  }
  if (status === undefined) return "无法连接服务器，请确认后端服务已启动";
  if (status === 401) return "用户名或密码错误";
  if (status === 403) return "没有权限执行该操作";
  if (status && status >= 500) return "服务端内部错误，请查看后端日志";
  return fallback;
}

// ---------- API ----------
export const loginApi = (username: string, password: string) =>
  // skipErrorToast：登录失败由登录页就地显示，不走全局 toast
  api
    .post("/auth/login", { username, password }, { skipErrorToast: true } as any)
    .then((resp) => {
      // 本次登录成功即复位「被顶下线」提示标志
      resetSessionSuperseded();
      return resp;
    });
// 刷新令牌在 HttpOnly Cookie 里，前端不传参，服务端自行读取并清理
export const logoutApi = () =>
  axios.post("/api/auth/logout", null, { withCredentials: true });

export const meApi = () => api.get<User>("/auth/me");

/**
 * 登录唯一性心跳：账号在别处登录后，服务端下一次校验就会返回 401(session_superseded)。
 * 前端定时调用它，保证用户即使静置不动，也能及时看到「已在别处登录」的提示。
 * 顺带充当访问令牌的提前续期（30 分钟过期，靠 refresh 静默换新）。
 */
export const heartbeatApi = () =>
  api.get<User>("/auth/me", { skipErrorToast: true } as any);

export interface LoginSession {
  family_id: string;
  user_agent: string;
  device: string;
  created_at: string;
  expires_at: string;
  current: boolean;
}

export const sessionsApi = () => api.get<{ items: LoginSession[] }>("/auth/sessions");
export const revokeSessionApi = (familyId: string) =>
  api.delete(`/auth/sessions/${familyId}`);
export const revokeOtherSessionsApi = () => api.delete("/auth/sessions");

export const changePasswordApi = (oldPassword: string, newPassword: string) =>
  api.post("/auth/change-password", {
    old_password: oldPassword,
    new_password: newPassword,
  });

export const productsApi = () => api.get<Product[]>("/products");
export const createProductApi = (data: { name: string; description: string }) =>
  api.post("/products", data);
export const updateProductApi = (id: number, data: { name: string; description: string }) =>
  api.patch(`/products/${id}`, data);
export const deleteProductApi = (id: number) => api.delete(`/products/${id}`);

export const projectsApi = (productId: number) =>
  api.get<Project[]>(`/products/${productId}/projects`);
export interface ProjectFormValues {
  name: string;
  description?: string;
  git_url: string;
  default_branch: string;
  language_hint: string;
  auth_user?: string;
  auth_token?: string;
}

export const createProjectApi = (productId: number, data: ProjectFormValues) =>
  api.post<Project>(`/products/${productId}/projects`, data);
export const updateProjectApi = (projectId: number, data: Partial<ProjectFormValues> & { clear_auth?: boolean }) =>
  api.patch<Project>(`/projects/${projectId}`, data);
export const projectApi = (id: number) => api.get<Project>(`/projects/${id}`);
export const branchesApi = (projectId: number) =>
  api.get<Branch[]>(`/projects/${projectId}/branches`);
export const testConnectionApi = (projectId: number) =>
  api.post(`/projects/${projectId}/test-connection`);
export const syncProjectApi = (projectId: number) =>
  api.post(`/projects/${projectId}/sync-now`);

/** 「去提问」前的自动同步结果（新鲜度判断全部在服务端按服务端时间完成） */
export interface EnsureSyncResult {
  synced: boolean;
  reason: "fresh" | "synced" | "failed" | "busy";
  ok: boolean;
  message: string;
  server_time: string;
  last_synced_at: string | null;
  age_seconds: number | null;
  max_age_seconds: number;
}
export const ensureProjectSyncApi = (projectId: number) =>
  api.post<EnsureSyncResult>(`/projects/${projectId}/ensure-sync`, null, {
    // 失败由调用方决定是否提示（不阻塞提问），避免全局弹一次错误再弹一次说明
    skipErrorToast: true,
  } as any);
export const deleteProjectApi = (projectId: number) =>
  api.delete(`/projects/${projectId}`);

/** 产品权限申请记录（申请-审批流） */
export interface PermissionRequestItem {
  id: number;
  user_id: number;
  username: string;
  product_id: number;
  product_name: string;
  reason: string;
  status: "pending" | "approved" | "rejected" | "cancelled";
  created_at: string | null;
  reviewer_name: string | null;
  reviewed_at: string | null;
  review_note: string;
}
export const myPermissionRequestsApi = () =>
  api.get<PermissionRequestItem[]>("/permission-requests/mine");
export const createPermissionRequestApi = (productId: number, reason: string) =>
  api.post("/permission-requests", { product_id: productId, reason });
export const cancelPermissionRequestApi = (id: number) =>
  api.delete(`/permission-requests/${id}`);
export const listPermissionRequestsApi = (params: {
  status?: string; keyword?: string; page?: number; page_size?: number;
}) => api.get<{ items: PermissionRequestItem[]; total: number; page: number; page_size: number }>(
  "/permission-requests", { params },
);
export const reviewPermissionRequestApi = (
  id: number, action: "approve" | "reject", note = "",
) => api.post(`/permission-requests/${id}/review`, { action, note });
export const pendingPermissionCountApi = () =>
  api.get<{ count: number }>("/permission-requests/pending-count");

export const auditLogsApi = (params: {
  keyword?: string; username?: string; page?: number; page_size?: number;
}) => api.get<Paged<any>>("/admin/audit-logs", { params });

export interface AdminSettingsData {
  auto_sync_enabled: boolean;
  auto_sync_interval_minutes: number;
  daily_question_limit: number;
  last_run_at: string | null;
  last_run_summary: { total: number; ok: number; failed: number } | null;
  last_run_results: { project_id: number; name: string; ok: boolean | null; message: string }[];
  auto_index_enabled: boolean;
  hybrid_search: boolean;
  mcp_tool_enabled: boolean;
  embedding_enabled: boolean;
  embedding_configured: boolean;
  embedding_base_url: string;
  embedding_model: string;
  embedding_key_tail: string;
  embedding_dim: number;
  embedding_batch_size: number;
  embedding_concurrency: number;
  index_max_branches_per_project: number;
  index_build_concurrency: number;
  analysis_max_concurrent: number;
}
export const adminSettingsApi = () => api.get<AdminSettingsData>("/admin/settings");
export const updateAdminSettingsApi = (patch: {
  auto_sync_enabled?: boolean; auto_sync_interval_minutes?: number;
  daily_question_limit?: number;
  auto_index_enabled?: boolean; hybrid_search?: boolean; mcp_tool_enabled?: boolean;
  embedding_enabled?: boolean;
  embedding_base_url?: string; embedding_model?: string;
  embedding_api_key?: string;
  embedding_batch_size?: number; embedding_concurrency?: number;
  index_max_branches_per_project?: number;
  index_build_concurrency?: number;
  analysis_max_concurrent?: number;
}) => api.put<AdminSettingsData>("/admin/settings", patch);
export const adminSettingsSyncNowApi = () =>
  api.post<{ message: string; last_run: any }>("/admin/settings/sync-now");
export const embeddingTestApi = (body: {
  base_url?: string; api_key?: string; model?: string;
}) =>
  api.post<{ ok: boolean; message: string; dim: number }>(
    "/admin/settings/embedding-test", body,
  );

// ---------- 语义索引（分支级：一个项目的每个分支各自一份索引） ----------
export interface BranchIndex {
  branch: string;
  is_default: boolean;
  status: "none" | "running" | "ok" | "error";
  commit: string;
  stats: {
    stage?: string;
    files?: number; chunks?: number; symbols?: number; dim?: number;
    model?: string; reused?: number; total?: number; done?: number;
    batch?: number; concurrency?: number; evicted?: number;
  } | null;
  error: string;
  chunk_count: number;
  indexed_at: string | null;
  last_used_at: string | null;
}
export interface IndexingItem {
  project_id: number;
  project_name: string;
  product_name: string;
  default_branch: string;
  branches: BranchIndex[];
  repo_status: string;
  last_synced_at: string | null;
}
export const indexingStatusApi = () =>
  api.get<{
    embedding_enabled: boolean;
    max_branches: number;
    items: IndexingItem[];
  }>("/admin/indexing");
export const indexRebuildApi = (projectId: number, branch?: string, force = false) =>
  api.post<{ message: string }>(`/admin/indexing/${projectId}/rebuild`, {
    branch: branch || null, force,
  });
export const indexClearApi = (projectId: number, branch?: string) =>
  api.post<{ message: string }>(`/admin/indexing/${projectId}/clear`, null, {
    params: branch ? { branch } : undefined,
  });
export const indexSearchTestApi = (
  projectId: number, q: string, branch?: string, topK = 8,
) =>
  api.get<{
    branch: string;
    commit: string;
    items: {
      file: string; line_start: number; line_end: number;
      symbol: string; score: number; content: string;
    }[];
  }>(`/admin/indexing/${projectId}/search`, {
    params: { q, top_k: topK, ...(branch ? { branch } : {}) },
  });

// ---------- 质量报表 ----------
export interface QualitySummary {
  window_days: number;
  total: number;
  done: number;
  failed: number;
  in_flight: number;
  done_rate: number | null;
  answer_types: Record<string, number>;
  analysis_done: number;
  confidence: Record<string, number>;
  citation: {
    questions: number; checked: number; verified: number; pass_rate: number | null;
  };
  avg_tokens: number | null;
  avg_rounds: number | null;
  avg_duration_seconds: number | null;
  tools: {
    calls: number;
    success_rate: number | null;
    invalid_argument_rate: number | null;
    avg_duration_ms: number | null;
  };
  conversations: {
    total: number; single_round: number; multi_round: number;
    first_try_resolved_rate: number | null;
  };
  feedback: {
    good: number; partial: number; bad: number;
    total: number; feedback_rate: number | null;
  };
  rephrase: {
    count: number; rate: number | null;
  };
  trend: { day: string; questions: number; tokens: number }[];
  top_projects: { name: string; count: number }[];
}
export const qualitySummaryApi = (days = 30) =>
  api.get<QualitySummary>("/admin/quality/summary", { params: { days } });

/** 取消分析中的提问（排队中立即取消；运行中在下一轮边界停止） */
export const cancelQuestionApi = (id: number) =>
  api.post<{ message: string }>(`/questions/${id}/cancel`);
/** 重试失败的提问：清空上轮结果重新入队 */
export const retryQuestionApi = (id: number) =>
  api.post<{ message: string; question_id: number }>(`/questions/${id}/retry`);

// ---------- 提问反馈（bad case 用户标注） ----------
export interface FeedbackData {
  verdict: "good" | "partial" | "bad";
  reason_tags: string[];
  comment: string;
  updated_at: string | null;
}
export const getFeedbackApi = (questionId: number) =>
  api.get<FeedbackData | null>(`/questions/${questionId}/feedback`);
export const setFeedbackApi = (
  questionId: number,
  data: { verdict: string; reason_tags?: string[]; comment?: string },
) => api.post<FeedbackData>(`/questions/${questionId}/feedback`, data);

// ---------- 坏例清单（bad case = 用户标注 ∪ 引用疑似 ∪ 分析失败） ----------
export interface BadcaseItem {
  question_id: number;
  content: string;
  project_id: number;
  project_name: string;
  product_id: number;
  branch: string;
  status: string;
  error: string;
  username: string;
  created_at: string | null;
  feedback: {
    verdict: "good" | "partial" | "bad";
    reason_tags: string[];
    comment: string;
    updated_at: string | null;
  } | null;
  citation_suspect: { checked: number; verified: number } | null;
  converted_case_id: number | null;
  conversation_id: number | null;
  // 疑似换措辞重问（同会话相邻提问相似度超阈值，辅助证据）
  rephrase_suspect: boolean;
  // 处置状态机：open=待处理 / triaged=已归因 / converted=已转用例 / ignored=已忽略
  badcase_status: string;
  badcase_cause: string;
  badcase_note: string;
  // 索引状态：missing=从未构建 / stale=索引落后于分支最新 head
  index_info: {
    indexed_commit: string;
    head_commit: string;
    missing: boolean;
    stale: boolean;
  } | null;
}
export const badcasesApi = (params: {
  signal: "marked" | "citation" | "failed";
  project_id?: number;
  days?: number;
  page?: number;
  page_size?: number;
}) => api.get<Paged<BadcaseItem>>("/admin/badcases", { params });
export const convertBadcaseApi = (questionId: number) =>
  api.post<{ id: number; message: string }>(
    `/admin/badcases/${questionId}/convert`, null,
  );
export const triageBadcaseApi = (
  questionId: number,
  data: { status: string; cause?: string; note?: string },
) => api.post<{ message: string; status: string }>(
  `/admin/badcases/${questionId}/triage`, data,
);

// ---------- 测试集（bad case 回归） ----------
export interface TestCaseData {
  id: number;
  project_id: number;
  project_name: string;
  branch: string;
  title: string;
  content: string;
  expect: {
    keywords_all?: string[];
    keywords_any?: string[];
    expected_files?: string[];
    require_citation_pass?: boolean;
    min_confidence?: string;
    should_refuse?: boolean;
  };
  source: "manual" | "bad_case";
  source_question_id: number | null;
  enabled: boolean;
  created_by: number;
  created_by_name: string;
  created_at: string | null;
  updated_at: string | null;
  last_verdict?: string;
  last_run_id?: number | null;
}
export const testCasesApi = (params?: {
  project_id?: number; keyword?: string; page?: number; page_size?: number;
}) => api.get<Paged<TestCaseData>>("/admin/test-cases", { params });
export const createTestCaseApi = (data: {
  project_id: number; branch?: string; title?: string;
  content: string; expect?: Record<string, any>; enabled?: boolean;
}) => api.post<TestCaseData>("/admin/test-cases", data);
export const updateTestCaseApi = (
  id: number,
  data: {
    project_id: number; branch?: string; title?: string;
    content: string; expect?: Record<string, any>; enabled?: boolean;
  },
) => api.put<TestCaseData>(`/admin/test-cases/${id}`, data);
export const deleteTestCaseApi = (id: number) =>
  api.delete<{ ok: boolean }>(`/admin/test-cases/${id}`);
// 批量导出：直接取 blob 存文件；导入：project_id 决定落到哪个项目
export const exportTestCasesApi = (projectId?: number) =>
  api.get<Blob>("/admin/test-cases/export", {
    params: { project_id: projectId }, responseType: "blob",
  });
export const importTestCasesApi = (data: {
  project_id: number;
  branch?: string;
  cases: {
    title?: string; content: string; branch?: string;
    expect?: Record<string, any>; enabled?: boolean;
  }[];
  skip_existing?: boolean;
}) => api.post<{
  created: number; skipped: number; total: number;
  project_id: number; project_name: string;
}>("/admin/test-cases/import", data);

export interface TestRunItemData {
  id: number;
  case_id: number;
  case_title: string;
  case_content: string;
  question_id: number | null;
  verdict: "pass" | "partial" | "fail" | "error" | "";
  checks: { name: string; passed: boolean; detail: string }[];
  error: string;
  tokens_used: number;
  rounds_used: number;
  duration_seconds: number;
  question_status: string;
  answer_summary: string;
  cited_files: string[];
}

export interface TestRunData {
  id: number;
  project_id: number;
  project_name: string;
  branch: string;
  base_commit: string;
  llm_config_id: number | null;
  model_name: string;
  thinking: string;
  status: "running" | "done" | "failed";
  total: number;
  passed: number;
  partial: number;
  failed: number;
  finished: number;
  tokens_used: number;
  error: string;
  created_by: number;
  created_by_name: string;
  created_at: string | null;
  finished_at: string | null;
  // 当前索引 commit 与跑批 commit 的对照；不一致时结果可能受索引过期影响
  index_commit: string;
  index_match: boolean;
  items?: TestRunItemData[];
}
export const createTestRunApi = (data: {
  project_id: number;
  branch: string;
  llm_config_id?: number | null;
  thinking?: string;
  case_ids?: number[];
}) => api.post<TestRunData>("/admin/test-runs", data);
export const testRunsApi = (params?: {
  project_id?: number; page?: number; page_size?: number;
}) =>
  api.get<Paged<TestRunData> & { active?: boolean }>("/admin/test-runs", { params });
export const testRunApi = (id: number) =>
  api.get<TestRunData>(`/admin/test-runs/${id}`);
export const cancelTestRunApi = (id: number) =>
  api.post<{ message: string }>(`/admin/test-runs/${id}/cancel`);

export const usersApi = () => api.get<any[]>("/users");
export const createUserApi = (data: { username: string; password: string; role: string }) =>
  api.post("/users", data);
export const patchUserApi = (id: number, data: UserPatch) => api.patch(`/users/${id}`, data);
export const userProductsApi = (id: number) =>
  api.get<Product[]>(`/users/${id}/products`);
export const grantProductApi = (userId: number, productId: number) =>
  api.post(`/users/${userId}/products`, { product_id: productId });
export const revokeProductApi = (userId: number, productId: number) =>
  api.delete(`/users/${userId}/products/${productId}`);

// ---------- 提问截图（多模态） ----------
export interface Attachment {
  id: string;
  name: string;
  size: number;
  mime: string;
}

/** 上传一张截图（先上传拿 id，再随提问提交；单张 ≤6MB，png/jpg/webp） */
export const uploadAttachmentApi = (file: File) => {
  const fd = new FormData();
  fd.append("file", file);
  return api.post<Attachment>("/attachments", fd, {
    headers: { "Content-Type": "multipart/form-data" },
  });
};

/** 删除尚未随提问提交的截图（输入框里移除缩略图时调用） */
export const deleteAttachmentApi = (id: string) =>
  api.delete<{ ok: boolean }>(`/attachments/${id}`);

/** 按 id 拉取图片二进制：<img> 带不了鉴权头，用 axios 拉 blob 再转 objectURL */
export const attachmentBlobApi = (id: string) =>
  api.get(`/attachments/${id}`, { responseType: "blob" });

// ---------- 多轮会话 ----------
// 单轮提问接口已下线：提问统一走 /conversations（首轮）与 /conversations/followup（追问）；
// /questions/{id}/events（SSE 进度流）仍由会话轮次复用，见 streamQuestionEvents。
export interface Conversation {
  id: number;
  product_id: number;
  project_id: number;
  branch: string;
  base_commit: string;
  title: string;
  question_count: number;
  tokens_used: number;
  /** 会话级思考档位：该会话最近一次选定的档位，换设备打开时据此恢复 */
  thinking: string;
  /** 会话级模型选择：该会话最近一次选定的配置，null/已删除则回落默认 */
  llm_config_id?: number | null;
  active: boolean;
  created_at: string;
  updated_at: string | null;
  product_name: string;
  project_name: string;
  questions?: Question[];
}

/** 本轮提问的模型参数：模型配置由用户选择，思考程度为 reasoning effort */
export interface AskModelOptions {
  llm_config_id?: number | null;
  thinking?: string;
}

/** 追问：基于某条提问发起下一轮；若该提问尚无会话，后端自动创建会话并把它编为第 1 轮 */
export const followupApi = (
  questionId: number, content: string, attachments: Attachment[] = [],
  opts: AskModelOptions = {},
) => api.post<Question>("/conversations/followup", {
  question_id: questionId,
  content,
  attachments,
  llm_config_id: opts.llm_config_id ?? null,
  thinking: opts.thinking || "low",
});
/** 创建会话并发起首轮提问（聊天页「新建会话」入口） */
export const createConversationApi = (data: {
  product_id: number;
  project_id: number;
  branch: string;
  content: string;
  attachments?: Attachment[];
  llm_config_id?: number | null;
  thinking?: string;
}) => api.post<Conversation & { first_question_id: number }>("/conversations", data);
export interface Paged<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}
export const conversationsApi = (params?: { page?: number; page_size?: number; keyword?: string }) =>
  api.get<Paged<Conversation>>("/conversations", { params });

/** 会话级设置：只传要改的字段（省略 = 不动），换设备进入会话时据此恢复下拉 */
export interface ConversationSettings {
  thinking?: string;
  llm_config_id?: number | null;
}
export const setConversationSettingsApi = (convId: number, patch: ConversationSettings) =>
  api.patch<{ ok: boolean; thinking: string; llm_config_id: number | null }>(
    `/conversations/${convId}/settings`, patch,
  );

/** 管理端全量问答检索条目（/admin/questions） */
export interface AdminQuestionItem {
  id: number;
  user_id: number;
  username: string;
  product_id: number;
  product_name: string;
  project_id: number;
  project_name: string;
  branch: string;
  conversation_id: number | null;
  seq: number;
  content: string;
  has_attachments: boolean;
  status: "queued" | "running" | "done" | "failed";
  error: string;
  tokens_used: number;
  // 用量拆分（纯计数口径）：输入=上下文重发部分，输出=模型生成（含思考）
  prompt_tokens?: number;
  completion_tokens?: number;
  rounds_used: number;
  created_at: string | null;
  finished_at: string | null;
}
export const adminQuestionsApi = (params: {
  keyword?: string; status?: string; product_id?: number;
  project_id?: number; user_id?: number; page?: number; page_size?: number;
}) => api.get<Paged<AdminQuestionItem>>("/admin/questions", { params });
export const conversationApi = (id: number) =>
  api.get<Conversation>(`/conversations/${id}`);
export const deleteConversationApi = (id: number) =>
  api.delete<{ ok: boolean; deleted_questions: number }>(`/conversations/${id}`);

// SSE 进度流（EventSource 无法自定义请求头，用 fetch + ReadableStream 手动解析）
export interface ProgressEvent {
  type: "info" | "round" | "tool" | "delta" | "end";
  text?: string;
  round?: number;
  commentary?: string; // round：模型本层的分析思路
  tools?: { name: string; brief?: string }[];
  name?: string; // tool：工具名
  brief?: string; // tool：参数摘要
  summary?: string; // tool：结果摘要
  // 截至该事件时的累计 token 消耗（分析过程中实时增长；end 事件为最终值）
  tokens?: number;
  // round：本轮这一次调用自身的输入/输出（输入逐轮上涨 = 上下文在膨胀）
  input_tokens?: number;
  output_tokens?: number;
  // end：最终的输入/输出拆分与轮数（口径纯计数，不含缓存折扣）
  prompt_tokens?: number;
  completion_tokens?: number;
  rounds?: number;
  round_limit?: number;
  status?: "done" | "failed";
  error?: string;
}

export async function streamQuestionEvents(
  id: number,
  onEvent: (ev: ProgressEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  // access token 只在内存里；冷启动（刚刷新页面）先走一次 Cookie 续期
  if (!accessToken) await bootstrapSession();
  const open = () =>
    fetch(`/api/questions/${id}/events`, {
      headers: accessToken ? { Authorization: `Bearer ${accessToken}` } : {},
      credentials: "same-origin",
      signal,
    });
  let resp = await open();
  if (resp.status === 401) {
    // 走的是原生 fetch，不经过 axios 拦截器：access token 恰好过期时必须自己续期，
    // 否则流直接抛错、页面永久停在「分析中」。
    const user = await refreshOnce();
    if (!user) throw new Error("HTTP 401");
    resp = await open();
  }
  if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i);
      buf = buf.slice(i + 2);
      for (const line of chunk.split("\n")) {
        if (line.startsWith("data: ")) {
          try {
            onEvent(JSON.parse(line.slice(6)));
          } catch {
            /* 忽略无法解析的片段 */
          }
        }
      }
    }
  }
}

export const llmConfigsApi = () => api.get<LlmConfig[]>("/llm-configs");
export const createLlmConfigApi = (data: LlmConfigInput) => api.post("/llm-configs", data);
export const updateLlmConfigApi = (id: number, data: LlmConfigInput) =>
  api.patch(`/llm-configs/${id}`, data);
export const testLlmApi = (data: LlmConfigInput) =>
  api.post<TestResult>("/llm-configs/test", data);
export const testExistingLlmApi = (id: number) =>
  api.post<TestResult>(`/llm-configs/${id}/test`);
/** 提问页用：当前默认模型是否支持图片输入 */
export const modelCapabilityApi = () =>
  api.get<ModelCapability>("/llm-configs/capabilities");

/** 提问页可选的模型配置与思考程度选项（普通用户可读，不含密钥） */
export interface AvailableModel {
  id: number;
  name: string;
  model: string;
  vision_support: "unknown" | "yes" | "no";
  is_default: boolean;
}
export interface ThinkingLevel {
  value: string;
  label: string;
}
export interface AvailableModels {
  items: AvailableModel[];
  thinking_levels: ThinkingLevel[];
  /** 新建会话的默认档位（后端下发，避免前后端各写一份） */
  default_thinking?: string;
}
export const availableModelsApi = () =>
  api.get<AvailableModels>("/llm-configs/available");
export const deleteLlmConfigApi = (id: number) => api.delete(`/llm-configs/${id}`);

// ---------- 用量统计（只读用量台账 token_usages） ----------

export interface UsageTotals {
  prompt: number;
  completion: number;
  total: number;
  questions: number;
  done: number;
  failed: number;
  rounds: number;
  avg_per_question: number;
  peak: { tokens: number; day: string | null } | null;
}

export interface UsageModelRow {
  model: string;
  questions: number;
  prompt: number;
  completion: number;
  total: number;
  share: number;
}

export interface UsageDayRow {
  day: string;
  prompt: number;
  completion: number;
  total: number;
  questions: number;
}

export interface UsageEmbeddingDetail {
  detail: string;
  name: string;
  calls: number;
  prompt: number;
  total: number;
}

export interface UsageEmbedding {
  totals: { prompt: number; completion: number; total: number };
  by_detail: UsageEmbeddingDetail[];
  by_model: { model: string; prompt: number; total: number }[];
}

export interface UsageOverview {
  scope: { user_id: number | null; username: string };
  range: { start: string | null; end: string | null };
  totals: UsageTotals;
  by_model: UsageModelRow[];
  by_day: UsageDayRow[];
  embedding: UsageEmbedding | null;
  ledger_note: string;
}

export interface ViewableUser {
  id: number;
  username: string;
  role: string;
}

export interface UsageQuestionRow {
  id: number;
  question_id: number | null;
  conversation_id: number | null;
  excerpt: string;
  project_name: string;
  model_name: string;
  thinking: string;
  status: string;
  source: string;
  rounds: number;
  prompt_tokens: number;
  completion_tokens: number;
  tokens_used: number;
  created_at: string | null;
}

export interface UsageRangeParams {
  start?: string;
  end?: string;
  days?: number;
  user_id?: number;
  /** 仅 admin+：自己 + 全部角色低于自己的账号的合计（与 user_id 互斥） */
  all_users?: boolean;
  model?: string;
  project_id?: number;
  include_test?: boolean;
  include_embedding?: boolean;
  tz_offset?: number;
}

export const usageViewableUsersApi = () =>
  api.get<{ items: ViewableUser[] }>("/usage/viewable-users");
export const usageOverviewApi = (params: UsageRangeParams) =>
  api.get<UsageOverview>("/usage/overview", { params });
export const usageProjectsApi = () =>
  api.get<{ items: { id: number; name: string }[] }>("/usage/projects");
export const usageQuestionsApi = (
  params: UsageRangeParams & { page?: number; page_size?: number }
) => api.get<{ items: UsageQuestionRow[]; total: number; page: number }>("/usage/questions", { params });
