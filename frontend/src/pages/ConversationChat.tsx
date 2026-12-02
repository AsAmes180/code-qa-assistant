// 聊天式提问页（系统的核心交互）：新建会话的三级选择 + 多轮追问 + 实时分析过程。
//
// 页面状态分三块，读代码时建议按这个顺序：
// 1) 选择态（仅新建会话）：产品 → 项目 → 分支，三者都齐才允许发送；
// 2) 轮次列表：conv.questions 按 seq 渲染，每轮一个 <Turn>；正在跑的那轮接 SSE 实时更新；
// 3) 输入区：提问、截图、模型/思考档位下拉。
//
// 跨轮次的复杂状态拆在三个 hook 里（useConversationSettings / useAttachments /
// useChatStream），本组件只负责会话加载、三级选择、发送编排与三段式布局。
//
// 几个必须知道的约定：
// - /conversations/new 是静态路由，useParams().id 是 undefined 而不是 "new"；
// - 追问必须串行：会话里还有 running 的轮次时禁止发送（历史结论要作为上下文）；
// - 档位/模型改动会合并节流后 PATCH 回会话（hook 的 flushSettings），发送前先 flush，
//   否则「改完立刻发送 + 立刻刷新」会让会话记录停在旧值；
// - SSE 断线/刷新后再进来，靠「发现仍有 running 轮次 → 重新连流」恢复现场，
//   所以不需要前端持久化任何流式内容。

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Button, Card, Input, Select, Space, Spin, Tag, Tooltip, Typography, message,
} from "antd";
import { CloseOutlined, PlusOutlined, PictureOutlined } from "@ant-design/icons";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import {
  Attachment, Branch, branchesApi, Conversation,
  conversationApi, createConversationApi, deleteAttachmentApi, followupApi,
  modelCapabilityApi, ModelCapability,
  Product, productsApi, Project, projectsApi, Question,
} from "../api";
import { ScreenshotItem } from "../Screenshots";
import Turn from "../components/chat/Turn";
import { DEFAULT_THINKING, MAX_SHOTS, THINKING_SHORT } from "../components/chat/shared";
import { useAttachments } from "../hooks/useAttachments";
import { useChatStream } from "../hooks/useChatStream";
import { useConversationSettings, NavPick } from "../hooks/useConversationSettings";

const { TextArea } = Input;
const { Text } = Typography;

export default function ConversationChat() {
  const { id } = useParams();
  const nav = useNavigate();
  const location = useLocation();
  // /conversations/new 是静态路由，useParams().id 为 undefined（不是 "new"）
  const isNew = !id || id === "new";
  const convId = isNew ? null : Number(id);

  // ---- 新建会话：三级选择 ----
  const [products, setProducts] = useState<Product[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [branches, setBranches] = useState<Branch[]>([]);
  const [productId, setProductId] = useState<number | null>(null);
  const [projectId, setProjectId] = useState<number | null>(null);
  const [branch, setBranch] = useState<string | null>(null);

  // ---- 会话 ----
  const [conv, setConv] = useState<Conversation | null>(null);
  const [loading, setLoading] = useState(!isNew);
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  // 是否有轮次正在分析（头部汇总是否叠加实时增量的开关，避免结束后重复计数）
  const isAnalyzing = Boolean(
    conv?.questions?.some((q) => q.status === "queued" || q.status === "running"),
  );
  // 发送中的同步标记：Enter 连按时 state 还没更新（同一事件循环内），
  // 只有 ref 能挡住第二次 send → 否则会创建两个会话 / 两轮重复追问。
  const sendingRef = useRef(false);
  // 当前会话 id 的镜像：load() 回来时要判断「是不是已经切走了」
  const convIdRef = useRef<number | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const firstScrollRef = useRef(true);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  // 当前默认模型的视觉能力：只用来提示，真正拦截在后端分析阶段
  const [cap, setCap] = useState<ModelCapability | null>(null);
  useEffect(() => { modelCapabilityApi().then(({ data }) => setCap(data)).catch(() => undefined); }, []);

  // ---- 跨轮次状态（抽成 hook）----
  const navPick = (location.state || null) as NavPick | null;
  const settings = useConversationSettings(navPick, conv, isNew, convId);
  const attachments = useAttachments();
  const {
    cfgId, thinking, models, thinkingLevels, selectedModel,
    flushSettings, settleFromServer, clearTouched, resetSettings,
  } = settings;
  const { shots, setShots, uploading, fileRef, addFiles, onPaste } = attachments;

  // load 必须先于 SSE hook 定义并保持稳定引用：SSE effect 依赖 load，
  // 若每次渲染都是新函数，会导致连接被反复 abort/重连。
  const load = useCallback(async () => {
    if (!convId) return;
    const reqId = convId;
    try {
      const { data } = await conversationApi(convId);
      // 请求在途时用户可能点了「新会话」或切到别的会话：此时绝不能把旧响应写回去，
      // 否则新会话页会直接渲染出上一个会话的全部消息，档位也会被旧值覆盖。
      if (convIdRef.current !== reqId) return;
      setConv(data);
      // 服务端数据到位，会话记录覆盖路由带来的「刚选的」档位（用户手动改过则保留）
      settleFromServer(data.thinking || DEFAULT_THINKING);
    } finally {
      if (convIdRef.current === reqId) setLoading(false);
    }
  }, [convId, settleFromServer]);

  const stream = useChatStream(conv, load);
  const { liveEvents, liveAnswer, liveTokens, resetForSwitch: resetStream } = stream;

  // 新建会话：加载产品列表；从产品列表「去提问」或会话页「新会话」进入时预选来源的三级选择
  useEffect(() => {
    if (!isNew) return;
    productsApi().then(async ({ data }) => {
      const list = data.filter((p: Product) => p.has_permission);
      setProducts(list);
      const st = location.state as
        { productId?: number; projectId?: number; branch?: string } | null;
      const preselect = st?.productId;
      if (preselect && list.some((p: Product) => p.id === preselect)) {
        await selectProduct(preselect, st?.projectId, st?.branch);
        // 用掉一次性状态，避免刷新/返回时仍残留
        nav("/conversations/new", { replace: true, state: null });
      }
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isNew]);

  // 重试本轮：清掉上一轮的流式残留后重拉会话，SSE effect 见新的 running 轮次会自行重连
  // （不要退回整页刷新：会丢失滚动位置与已加载状态）
  const onRetried = useCallback(async () => {
    resetStream();
    await load();
  }, [resetStream, load]);

  // /conversations/new 与 /conversations/:id 共用本组件，路由切换不会重新挂载：
  // 上一页的会话内容、流式事件、输入草稿若不清掉，就会出现「URL 已是新建页、
  // 正文还停留在上一会话」的残留。切到新建页回落默认档位；切到别的会话先清空
  // 再显示加载态，避免短暂闪出上一个会话的内容。
  useEffect(() => {
    convIdRef.current = convId;
    setConv(null);
    resetStream();
    firstScrollRef.current = true;
    clearTouched(); // 切任何会话都清「本次是否手动改过」痕迹
    if (isNew) {
      setText("");
      setShots([]);
      setSending(false);
      setLoading(false);
      resetSettings(); // 新建页：档位回落默认、清路由残留
    } else {
      setLoading(true); // 已有会话：档位由 load() 用服务端值覆盖
    }
  }, [convId, isNew, resetStream, resetSettings, clearTouched]);

  useEffect(() => { load(); }, [load]);

  const selectProduct = async (v: number, preferProjectId?: number, preferBranch?: string) => {
    setProductId(v); setProjectId(null); setBranch(null); setProjects([]); setBranches([]);
    const { data } = await projectsApi(v);
    setProjects(data);
    // 从产品列表某个项目「去提问」进入时，优先选该项目；否则默认第一个
    const target = (preferProjectId
      ? data.find((p: Project) => p.id === preferProjectId)
      : undefined) ?? data[0];
    if (target) {
      setProjectId(target.id);
      const { data: bs } = await branchesApi(target.id);
      setBranches(bs);
      // 从会话页「新会话」进入时优先沿用原会话的分支；不在列表（已删/已改）再回落默认
      const branchHit = preferBranch ? bs.find((b: Branch) => b.name === preferBranch) : undefined;
      setBranch(branchHit?.name
        ?? bs.find((b: Branch) => b.is_default)?.name
        ?? bs[0]?.name
        ?? null);
    }
  };

  const selectProject = async (v: number) => {
    setProjectId(v);
    const { data: bs } = await branchesApi(v);
    setBranches(bs);
    setBranch(bs.find((b: Branch) => b.is_default)?.name ?? bs[0]?.name ?? null);
  };

  // 滚动到底部：首次进入瞬时定位，之后平滑滚动
  useEffect(() => {
    const hasContent = isNew || (conv?.questions?.length || 0) > 0;
    if (!hasContent) return;
    bottomRef.current?.scrollIntoView({
      behavior: firstScrollRef.current ? "auto" : "smooth",
    });
    if (firstScrollRef.current) firstScrollRef.current = false;
  }, [isNew, conv?.questions?.length, liveEvents.length, liveAnswer.summary.length]);

  // 进入页面自动聚焦输入框
  useEffect(() => {
    if (!loading) inputRef.current?.focus();
  }, [loading, isNew]);

  // 发送：新建会话走 createConversationApi，追问走 followupApi（挂在最后一个 done 轮次上）。
  // 两个容易忽略的点：先 flush 掉待发的设置请求；追问必须基于已完成的轮次，否则历史上下文不完整。
  const send = async () => {
    // 防重入：Enter 路径不经过按钮的 loading 状态，连按两次会创建两个会话 /
    // 发两轮重复追问（每轮都烧 token）。用 ref 而不是 state，避免同一事件循环里读到旧值。
    if (sendingRef.current) return;
    const content = text.trim();
    if (!content && shots.length === 0) {
      message.warning("请输入问题，或粘贴一张截图");
      return;
    }
    if (content && content.length < 2 && shots.length === 0) {
      message.warning("请输入更具体的问题描述");
      return;
    }
    const attachmentsToSend = shots;
    sendingRef.current = true;
    setSending(true);
    try {
      // 先把节流窗口里还没提交的下拉改动发完：避免 PATCH 与提问并发，
      // 也避免「改完立刻发送、马上刷新页面」时会话记录的设置还是旧值
      await flushSettings();
      if (isNew) {
        if (!productId || !projectId || !branch) {
          message.warning("请先选择产品、项目和分支");
          return;
        }
        const { data } = await createConversationApi({
          product_id: productId, project_id: projectId, branch, content,
          attachments: attachmentsToSend,
          llm_config_id: cfgId, thinking,
        });
        setText("");
        setShots([]);
        // 带上刚选的档位/模型：新页面直接以正确值初始化，不先闪一下默认值
        nav(`/conversations/${data.id}`, {
          replace: true, state: { thinking, modelId: cfgId },
        });
      } else {
        if (!conv) return;
        const qs = conv.questions || [];
        const lastDone = [...qs].reverse().find((q) => q.status === "done");
        if (!lastDone) {
          message.warning("首轮分析尚未成功完成，暂不能追问；可重新发送该问题再试");
          return;
        }
        await followupApi(lastDone.id, content, attachmentsToSend, {
          llm_config_id: cfgId, thinking,
        });
        setText("");
        setShots([]);
        firstScrollRef.current = false;
        await load();
        inputRef.current?.focus();
      }
    } catch { /* 拦截器已提示 */ } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };

  // 「继续深挖」：上一轮被轮数上限截断时，用一句固定追问再跑一轮完整分析。
  // 为什么拆成新的一轮而不是让模型单轮跑更多轮：单条提问的成本随轮次近似平方增长
  // （每轮都要重发全部历史），拆轮既便宜又便于事后对照。
  const deepen = async (q: Question) => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    setSending(true);
    try {
      await flushSettings();
      await followupApi(
        q.id,
        "请继续深挖上一轮结论：把关键调用链再往下追一层（谁调用了它、它内部又调用了什么），"
        + "补充分支与异常情况下的行为差异，并核实上一轮 uncertainties 里列出的各点。",
        [],
        { llm_config_id: cfgId, thinking },
      );
      firstScrollRef.current = false;
      await load();
    } catch { /* 拦截器已提示 */ } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };

  if (loading) return <Spin style={{ display: "block", margin: "80px auto" }} />;

  const qs = conv?.questions || [];
  const busy = Boolean(conv?.active);
  const canSend = (isNew
    ? Boolean(productId && projectId && branch)
    : Boolean(conv) && !busy) && !uploading && !sending;
  const sendTooltip = isNew
    ? undefined
    : busy
      ? "会话中还有分析未完成，结束后即可发送"
      : undefined;

  return (
    /* 三段式布局：顶部信息栏固定 / 消息流独立滚动 / 底部输入框固定。
       宽度撑满内容区，高度占满 .app-content（100vh - 顶栏 - 内边距）。 */
    <div style={{
      width: "100%", height: "calc(100vh - 96px)",
      display: "flex", flexDirection: "column", overflow: "hidden",
    }}>
      {/* 顶部：会话信息 / 新建选择器（固定，不随消息流滚动） */}
      <Card size="small" style={{ flexShrink: 0 }}>
        {isNew ? (
          <>
            <Space size={8} wrap style={{ width: "100%" }}>
              <Text strong>新会话：</Text>
              <Select
                showSearch optionFilterProp="label" style={{ minWidth: 180 }}
                placeholder="1. 选择产品" value={productId} onChange={(v) => selectProduct(v)}
                options={products.map((p) => ({ value: p.id, label: p.name }))}
              />
              <Select
                showSearch optionFilterProp="label" style={{ minWidth: 180 }}
                placeholder="2. 选择项目" value={projectId} onChange={selectProject}
                disabled={!productId}
                options={projects.map((p) => ({ value: p.id, label: p.name }))}
              />
              <Select
                showSearch optionFilterProp="label" style={{ minWidth: 180 }}
                placeholder="3. 选择分支" value={branch} onChange={setBranch}
                disabled={!projectId}
                options={branches.map((b) => ({
                  value: b.name,
                  label: b.name + (b.is_default ? "（默认）" : ""),
                }))}
              />
            </Space>
            <div style={{ marginTop: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                发送第一条提问后即创建会话，之后可在底部输入框连续追问。
              </Text>
            </div>
          </>
        ) : conv ? (
          <Space size={8} wrap style={{ width: "100%", justifyContent: "space-between" }}>
            <Space size={8} wrap>
              <Button type="link" style={{ padding: 0 }} onClick={() => nav("/conversations")}>
                ← 会话列表
              </Button>
              <Text strong ellipsis style={{ maxWidth: 360 }}>{conv.title}</Text>
              <Tag>{conv.product_name}</Tag>
              <Tag>{conv.project_name}</Tag>
              <Tag color="blue">{conv.branch}</Tag>
              {/* 有分析中的轮次时，头部汇总实时累加该轮已消耗的 token（结束后落库值接管） */}
              <Text type="secondary" style={{ fontSize: 12 }}>
                {conv.question_count} 轮 ·{" "}
                {((conv.tokens_used || 0) + (isAnalyzing ? liveTokens : 0)).toLocaleString()} Token
              </Text>
            </Space>
            <Tooltip title="另起一个新会话，沿用本会话的产品 / 项目 / 分支">
              <Button
                size="small" icon={<PlusOutlined />}
                onClick={() => nav("/conversations/new", {
                  state: { productId: conv.product_id, projectId: conv.project_id, branch: conv.branch },
                })}
              >
                新会话
              </Button>
            </Tooltip>
          </Space>
        ) : null}
      </Card>

      {/* 消息流：独立滚动区域，顶部信息栏与底部输入框不参与滚动 */}
      <div style={{ flex: "1 1 auto", minHeight: 0, overflowY: "auto", marginTop: 12, paddingRight: 4 }}>
        {!isNew && qs.length === 0 && (
          <Text type="secondary">会话为空。</Text>
        )}
        {qs.map((q) => (
          <Turn
            key={q.id} q={q}
            live={busy && q.id === (qs[qs.length - 1]?.id ?? -1) &&
              (q.status === "queued" || q.status === "running")}
            liveEvents={liveEvents}
            liveAnswer={liveAnswer}
            onRetried={onRetried}
            onDeepen={() => deepen(q)}
          />
        ))}
        <div ref={bottomRef} />
      </div>

      {/* 底部输入框：固定在下方，不遮挡消息流（消息区独立滚动） */}
      <Card size="small" style={{ flexShrink: 0, marginTop: 12 }}>
        {/* 待发送的截图：缩略图可单独删除；粘贴/拖拽/选择都会先上传 */}
        {(shots.length > 0 || uploading) && (
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 8, alignItems: "center" }}>
            {shots.map((a) => (
              <div key={a.id} style={{ position: "relative" }}>
                <ScreenshotItem item={a} size={64} />
                <Button
                  size="small" shape="circle" type="text"
                  icon={<CloseOutlined style={{ fontSize: 10 }} />}
                  onClick={() => {
                    setShots((prev) => prev.filter((x) => x.id !== a.id));
                    deleteAttachmentApi(a.id).catch(() => undefined);
                  }}
                  style={{
                    position: "absolute", top: -6, right: -6, width: 18, height: 18,
                    minWidth: 18, background: "rgba(0,0,0,0.55)", color: "#fff",
                  }}
                />
              </div>
            ))}
            {uploading && <Spin size="small" />}
          </div>
        )}
        <div
          onPaste={onPaste}
          onDrop={(e) => {
            const files = Array.from(e.dataTransfer?.files || []);
            if (files.length) { e.preventDefault(); addFiles(files); }
          }}
          onDragOver={(e) => { if (e.dataTransfer?.types?.includes("Files")) e.preventDefault(); }}
        >
        <TextArea
          ref={inputRef as any}
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder={
            isNew
              ? "描述你想了解的问题（例如：设备管理页面的【下发配置】按钮为什么置灰不可点？）"
              : busy
                ? "正在分析上一条提问，可先输入接下来的追问，分析结束后发送…"
                : "继续追问（会携带此前轮次的结论作为上下文），例如：那这个限制是什么时候加的？"
          }
          autoSize={{ minRows: 2, maxRows: 6 }}
          maxLength={4000}
          onPressEnter={(e) => {
            if (!e.shiftKey) { e.preventDefault(); if (canSend) send(); }
          }}
        />
        </div>
        <input
          ref={fileRef} type="file" accept="image/png,image/jpeg,image/webp" multiple
          style={{ display: "none" }}
          onChange={(e) => {
            if (e.target.files?.length) addFiles(e.target.files);
            e.target.value = "";  // 允许重复选择同一张图
          }}
        />
        <div style={{ marginTop: 8, display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <Space size={6} wrap>
            {/* 本轮模型选择：候选为管理员配置的模型，选中值随本轮提问提交 */}
            <Tooltip title="选择本轮分析使用的模型（不选则用管理员设定的默认模型）">
              <Space size={4}>
                <Text type="secondary" style={{ fontSize: 12 }}>模型</Text>
                <Select
                  size="small"
                  value={cfgId ?? undefined}
                  onChange={settings.onModelChange}
                  placeholder="默认"
                  disabled={models.length === 0}
                  popupMatchSelectWidth={false}
                  style={{ width: 168 }}
                  options={models.map((m) => ({ value: m.id, label: m.model }))}
                  optionRender={(o) => {
                    const m = models.find((x) => x.id === o.value);
                    if (!m) return o.label;
                    return (
                      <Space size={6}>
                        <span>{m.model}</span>
                        {m.is_default && <Tag color="blue" style={{ marginInlineEnd: 0 }}>默认</Tag>}
                        {m.vision_support === "no" && (
                          <Tag style={{ marginInlineEnd: 0 }}>仅文本</Tag>
                        )}
                        <Text type="secondary" style={{ fontSize: 12 }}>{m.name}</Text>
                      </Space>
                    );
                  }}
                />
              </Space>
            </Tooltip>
            {/* 思考档位：按服务商真实支持的 none/low/high/max 映射，不支持时自动降级；
                档位记在会话上，换设备打开同一会话仍是上次的选择 */}
            <Tooltip title="关闭思考最快最省 token，适合查函数/看配置；快速（默认）适合日常定位逻辑；标准与深度适合复杂链路推理。档位随会话保存，换设备打开仍是上次的选择；模型不支持某档位时自动降级，不会报错。">
              <Space size={4}>
                <Text type="secondary" style={{ fontSize: 12 }}>思考</Text>
                <Select
                  size="small"
                  value={thinking}
                  onChange={settings.onThinkingChange}
                  style={{ width: 84 }}
                  popupMatchSelectWidth={false}
                  options={
                    thinkingLevels.length
                      ? thinkingLevels.map((t) => ({
                          value: t.value,
                          label: THINKING_SHORT[t.value] ?? t.label,
                          title: t.label,
                        }))
                      : [{ value: DEFAULT_THINKING, label: "快速", title: "快速（轻思考）" }]
                  }
                />
              </Space>
            </Tooltip>
            <Tooltip title={`上传截图（也可直接 Ctrl+V 粘贴或拖拽），单次最多 ${MAX_SHOTS} 张`}>
              <Button
                size="small" icon={<PictureOutlined />} disabled={uploading}
                onClick={() => fileRef.current?.click()}
              >
                截图
              </Button>
            </Tooltip>
            <Text type="secondary" style={{ fontSize: 12 }}>
              Enter 发送，Shift+Enter 换行
            </Text>
            {(selectedModel?.vision_support ?? cap?.vision_support) === "no" && (
              <Text type="warning" style={{ fontSize: 12 }}>
                {(selectedModel?.model || cap?.model || "当前模型")} 仅支持文本，截图无法分析
              </Text>
            )}
          </Space>
          <Tooltip title={sendTooltip}>
            <Button
              type="primary" loading={sending} disabled={!canSend}
              onClick={send}
            >
              {isNew ? "发送并创建会话" : "发送"}
            </Button>
          </Tooltip>
        </div>
      </Card>
    </div>
  );
}
