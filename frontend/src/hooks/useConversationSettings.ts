// 本轮模型/思考档位选择，以及写回会话时的合并节流。
// 两个下拉共用一个 PATCH 接口：窗口内多次改动按会话合并字段、串行入链防乱序；
// 切会话/离开/发送前由调用方 flush，不依赖定时器窗口。
import { useCallback, useEffect, useRef, useState } from "react";
import {
  AvailableModel, availableModelsApi, Conversation, setConversationSettingsApi, ThinkingLevel,
} from "../api";
import { DEFAULT_THINKING, normalizeThinking, SETTINGS_FLUSH_MS } from "../components/chat/shared";

/** 路由 state 带来的初始选择（刚发送完跳过来时带上，避免先闪默认值） */
export interface NavPick {
  thinking?: string;
  modelId?: number | null;
}

export function useConversationSettings(
  navPick: NavPick | null,
  conv: Conversation | null,
  isNew: boolean,
  convId: number | null,
) {
  const [models, setModels] = useState<AvailableModel[]>([]);
  const [thinkingLevels, setThinkingLevels] = useState<ThinkingLevel[]>([]);
  const [cfgId, setCfgId] = useState<number | null>(null);
  // navPick 只在会话数据回来前有效：服务端一到就以会话记录为准（否则会长期压过会话值）
  const navPickRef = useRef(navPick);
  // 本组件在 /new 与 /:id 间切换不重新挂载，路由 state 可能后续才带入；
  // 随 navPick 引用变化同步。settleFromServer 置空后依赖未变，不会被旧值覆盖回来。
  useEffect(() => { navPickRef.current = navPick; }, [navPick]);
  const [thinking, setThinking] = useState(
    navPick?.thinking ? normalizeThinking(navPick.thinking) : DEFAULT_THINKING,
  );
  // 用户本次是否手动改过：改过就不再被会话里的旧值覆盖
  const thinkingTouchedRef = useRef(false);
  const modelTouchedRef = useRef(false);

  useEffect(() => {
    availableModelsApi().then(({ data }) => {
      setModels(data.items || []);
      setThinkingLevels(data.thinking_levels || []);
    }).catch(() => undefined);
  }, []);

  // 选中哪个模型：本次刚发送带到路由 state 的 > 会话记录的 > 管理员默认配置。
  // 会话记录的配置已被管理员删除/停用时自动回落默认，不发请求覆盖会话。
  useEffect(() => {
    if (!models.length || modelTouchedRef.current) return;
    const wanted = navPickRef.current?.modelId ?? conv?.llm_config_id ?? null;
    const hit = wanted ? models.find((m) => m.id === wanted) : undefined;
    if (hit) { setCfgId(hit.id); return; }
    // 会话数据还没回来时先别急着定，等 conv 到位再判断（避免闪成默认模型）
    if (!isNew && !conv) return;
    const fallback = models.find((m) => m.is_default) || models[0];
    setCfgId(fallback?.id ?? null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [models, conv?.id, conv?.llm_config_id, isNew]);

  const selectedModel = models.find((m) => m.id === cfgId) || null;

  const pendingSettingsRef = useRef(
    new Map<number, { thinking?: string; llm_config_id?: number }>(),
  );
  const settingsTimerRef = useRef<number | null>(null);
  const settingsChainRef = useRef<Promise<unknown>>(Promise.resolve());

  const flushSettings = useCallback(function run(): Promise<unknown> {
    if (settingsTimerRef.current != null) {
      window.clearTimeout(settingsTimerRef.current);
      settingsTimerRef.current = null;
    }
    const it = pendingSettingsRef.current.entries().next();
    if (it.done) return settingsChainRef.current;   // 无待发：等在飞的完成即可
    const [cid, patch] = it.value;
    pendingSettingsRef.current.delete(cid);
    settingsChainRef.current = settingsChainRef.current
      .catch(() => undefined)
      .then(() => setConversationSettingsApi(cid, patch))
      .catch(() => undefined)                       // 拦截器已提示，不重复弹
      .then(() => (pendingSettingsRef.current.size ? run() : undefined));
    return settingsChainRef.current;
  }, []);

  const queueSettings = (cid: number, patch: { thinking?: string; llm_config_id?: number }) => {
    const map = pendingSettingsRef.current;
    map.set(cid, { ...map.get(cid), ...patch });
    if (settingsTimerRef.current != null) window.clearTimeout(settingsTimerRef.current);
    settingsTimerRef.current = window.setTimeout(() => { void flushSettings(); }, SETTINGS_FLUSH_MS);
  };

  const onThinkingChange = (v: string) => {
    thinkingTouchedRef.current = true;
    setThinking(v);
    if (conv?.id) queueSettings(conv.id, { thinking: v });
  };
  const onModelChange = (v: number) => {
    modelTouchedRef.current = true;
    setCfgId(v);
    if (conv?.id) queueSettings(conv.id, { llm_config_id: v });
  };

  // 切会话 / 卸载时把窗口内没发出去的补上（Map 里记着各自的会话 id，不会串会话）
  useEffect(() => () => { void flushSettings(); }, [convId, flushSettings]);

  // load() 拿到服务端数据后调用：会话记录覆盖路由带来的值（用户手动改过则保留）
  const settleFromServer = useCallback((serverThinking: string) => {
    navPickRef.current = null;
    if (!thinkingTouchedRef.current) setThinking(serverThinking);
  }, []);

  // 清「本次是否手动改过」痕迹：切任何会话都要做（含已有会话，档位由 load 覆盖）
  const clearTouched = useCallback(() => {
    thinkingTouchedRef.current = false;
    modelTouchedRef.current = false;
  }, []);

  // 切到新建页：额外清路由残留、档位回落默认（已有会话不要调用，否则会先闪默认值）
  const resetForSwitch = useCallback(() => {
    clearTouched();
    navPickRef.current = null;
    setThinking(DEFAULT_THINKING);
  }, [clearTouched]);

  return {
    models, thinkingLevels, cfgId, thinking, selectedModel,
    onThinkingChange, onModelChange,
    flushSettings, settleFromServer, clearTouched,
    resetForSwitch, resetSettings: resetForSwitch,
  };
}
