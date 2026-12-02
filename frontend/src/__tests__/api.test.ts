/**
 * API 层的纯逻辑测试：错误信息提取、被顶下线判定、访问令牌的存取与请求头注入。
 *
 * 这一层是全部页面的公共依赖，出错的表现往往是"页面静默失败"或"提示驴唇不对马嘴"，
 * 所以对后端三种 detail 形态（字符串 / 422 数组 / 业务对象）逐一分组覆盖。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { AxiosError, AxiosHeaders } from "axios";

import {
  api,
  errorMessage,
  getAccessToken,
  isSessionSupersededError,
  setAccessToken,
} from "../api";

/** 造一个"后端返回了错误响应"的 AxiosError */
function makeAxiosError(status: number, detail?: unknown): AxiosError {
  const config = { headers: new AxiosHeaders(), url: "/questions" };
  return new AxiosError(
    `Request failed with status code ${status}`,
    String(status),
    config as never,
    {},
    {
      status,
      statusText: "",
      headers: {},
      config: config as never,
      data: { detail },
    } as never,
  );
}

describe("errorMessage", () => {
  it("detail 是字符串时原样返回（后端业务错误的主形态）", () => {
    expect(errorMessage(makeAxiosError(400, "分支不存在"))).toBe("分支不存在");
  });

  it("detail 是 422 校验数组时取第一条 msg", () => {
    const err = makeAxiosError(422, [{ msg: "字段必填", loc: ["body", "name"] }]);
    expect(errorMessage(err)).toBe("字段必填");
  });

  it("detail 是业务对象时回落到状态码文案（对象里没有 message）", () => {
    const err = makeAxiosError(403, { code: "forbidden" });
    expect(errorMessage(err)).toBe("没有权限执行该操作");
  });

  it("没有响应（断网/后端未启动）时提示连接失败", () => {
    const err = new AxiosError("Network Error", "ERR_NETWORK");
    expect(errorMessage(err)).toBe("无法连接服务器，请确认后端服务已启动");
  });

  it("401 且无 detail 时提示用户名或密码错误", () => {
    expect(errorMessage(makeAxiosError(401))).toBe("用户名或密码错误");
  });

  it("5xx 时提示查看后端日志", () => {
    expect(errorMessage(makeAxiosError(500))).toBe("服务端内部错误，请查看后端日志");
  });

  it("无响应的状态码但也没有网络错误时用 fallback", () => {
    expect(errorMessage(makeAxiosError(418), "自定义兜底")).toBe("自定义兜底");
  });

  it("空错误对象不会抛异常", () => {
    expect(errorMessage(null)).toBe("无法连接服务器，请确认后端服务已启动");
    expect(errorMessage(undefined, "兜底")).toBe("无法连接服务器，请确认后端服务已启动");
  });
});

describe("isSessionSupersededError", () => {
  it("detail.code 为 session_superseded 时判定为真", () => {
    const err = makeAxiosError(401, { code: "session_superseded", message: "已在别处登录" });
    expect(isSessionSupersededError(err)).toBe(true);
  });

  it("普通 401（detail 是字符串）判定为假", () => {
    expect(isSessionSupersededError(makeAxiosError(401, "登录已过期"))).toBe(false);
  });

  it("detail 是数组或缺失时判定为假，且不抛异常", () => {
    expect(isSessionSupersededError(makeAxiosError(401, [{ msg: "x" }]))).toBe(false);
    expect(isSessionSupersededError(makeAxiosError(401))).toBe(false);
    expect(isSessionSupersededError(null)).toBe(false);
  });
});

describe("访问令牌与请求头", () => {
  afterEach(() => {
    setAccessToken(null);
    api.defaults.adapter = undefined;
  });

  it("setAccessToken 后可读回", () => {
    setAccessToken("tok-1");
    expect(getAccessToken()).toBe("tok-1");
    setAccessToken(null);
    expect(getAccessToken()).toBeNull();
  });

  it("设置令牌后请求自动带 Authorization 头", async () => {
    setAccessToken("tok-2");
    let seen: string | undefined;
    api.defaults.adapter = async (config) => {
      seen = String(config.headers?.Authorization ?? "");
      return {
        data: { ok: true },
        status: 200,
        statusText: "OK",
        headers: {},
        config,
      };
    };
    await api.get("/health");
    expect(seen).toBe("Bearer tok-2");
  });

  it("未设置令牌时不带 Authorization 头", async () => {
    let seen: string | undefined = "unset";
    api.defaults.adapter = async (config) => {
      seen = config.headers?.Authorization as string | undefined;
      return { data: {}, status: 200, statusText: "OK", headers: {}, config };
    };
    await api.get("/health");
    expect(seen).toBeUndefined();
  });
});
