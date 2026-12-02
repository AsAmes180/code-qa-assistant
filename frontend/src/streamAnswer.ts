// 流式结论的增量解析：模型还在输出 JSON 时，就把能确定的部分先渲染出来。
//
// 为什么不用 JSON.parse：流式片段是半截 JSON（字符串未闭合、对象未收尾），
// parse 必然抛错。这里的做法是「手写一个极小解析器」：
//   1) 用正则定位字段起点（"summary": " 之后）；
//   2) 逐字符读字符串，遇到未完成就返回「已到达的部分」；
//   3) 数组只取**已闭合**的元素，最后一个未闭合的对象标 partial: true，前端显示「生成中」。
//
// 局限：只认结论这套固定结构（answer_type/summary/reasons/code_locations/conditions/
// uncertainties）；字段改名要同步改这里，否则页面会一直显示空白。

/** 流式结论 JSON 的增量解析：在模型尚未输出完时尽量取出可展示内容 */

import type { CodeLocation } from "./api";

export interface StreamCodeLocation extends CodeLocation {
  /** 该条目尚未生成完（snippet/explanation 可能不完整） */
  partial?: boolean;
}

export interface StreamAnswer {
  answerType: string;
  summary: string;
  reasons: string[];
  codeLocations: StreamCodeLocation[];
  conditions: string;
  uncertainties: string[];
}

/** 读取 raw[quoteIndex] 处的 JSON 字符串（未闭合时返回已到达的部分） */
export const readJsonString = (
  raw: string,
  quoteIndex: number,
): { value: string; closed: boolean; end: number } => {
  let out = "";
  let i = quoteIndex + 1;
  while (i < raw.length) {
    const ch = raw[i];
    if (ch === "\\") {
      const next = raw[i + 1];
      if (next === undefined) return { value: out, closed: false, end: raw.length };
      if (next === "n") out += "\n";
      else if (next === "t") out += "\t";
      else if (next === "r") out += "\r";
      else if (next === '"') out += '"';
      else if (next === "\\") out += "\\";
      else if (next === "/") out += "/";
      // 非法转义（JSON 不允许，但模型偶尔输出）：保留字符本身，别悄悄吞掉
      else if (next !== "u") out += next;
      if (next === "u") {
        const hex = raw.slice(i + 2, i + 6);
        if (hex.length < 4) return { value: out, closed: false, end: raw.length };
        const code = parseInt(hex, 16);
        if (!Number.isNaN(code)) out += String.fromCharCode(code);
        i += 6;
        continue;
      }
      i += 2;
      continue;
    }
    if (ch === '"') return { value: out, closed: true, end: i + 1 };
    out += ch;
    i += 1;
  }
  return { value: out, closed: false, end: raw.length };
};

/** 定位 `"field": "` 之后的引号位置（即字符串起点） */
const findStringFieldStart = (raw: string, field: string): number => {
  const m = raw.match(new RegExp(`"${field}"\\s*:\\s*"`));
  if (!m || m.index === undefined) return -1;
  return m.index + m[0].length - 1;
};

/** 提取流式 JSON 中某个字符串字段（未生成完时返回已到达的部分） */
export const extractStringField = (raw: string, field: string): string => {
  const start = findStringFieldStart(raw, field);
  if (start < 0) return "";
  return readJsonString(raw, start).value;
};

/** 提取流式 JSON 中字符串数组字段已完整生成的条目 */
export const extractStringArray = (raw: string, field: string): string[] => {
  const m = raw.match(new RegExp(`"${field}"\\s*:\\s*\\[`));
  if (!m || m.index === undefined) return [];
  let i = m.index + m[0].length;
  const out: string[] = [];
  while (i < raw.length) {
    const ch = raw[i];
    if (ch === " " || ch === "\n" || ch === "\r" || ch === "\t" || ch === ",") {
      i += 1;
      continue;
    }
    if (ch === "]") break;
    if (ch !== '"') break; // 对象数组（code_locations）走 extractObjectArray
    const r = readJsonString(raw, i);
    if (!r.closed) break; // 该条仍在生成，先不显示半句
    out.push(r.value);
    i = r.end;
  }
  return out;
};

/**
 * 解析一个 JSON 对象的字段（对象可能未闭合）。
 * 返回普通对象；字符串值取已到达的部分，数字值尽量转成 number。
 */
const parseObjectFields = (body: string): Record<string, string> => {
  const out: Record<string, string> = {};
  let i = 0;
  while (i < body.length) {
    while (i < body.length && /[\s,]/.test(body[i])) i += 1;
    if (i >= body.length || body[i] === "}" || body[i] === "]") break;
    if (body[i] !== '"') break;
    const key = readJsonString(body, i);
    if (!key.closed) break;
    i = key.end;
    while (i < body.length && /\s/.test(body[i])) i += 1;
    if (body[i] !== ":") break;
    i += 1;
    while (i < body.length && /\s/.test(body[i])) i += 1;
    if (body[i] === '"') {
      const val = readJsonString(body, i);
      out[key.value] = val.value;
      if (!val.closed) break;
      i = val.end;
      continue;
    }
    // 数字 / 数组 / 对象 / 字面量：读到同层的分隔符为止
    const start = i;
    let depth = 0;
    let inStr = false;
    let esc = false;
    while (i < body.length) {
      const ch = body[i];
      if (inStr) {
        if (esc) esc = false;
        else if (ch === "\\") esc = true;
        else if (ch === '"') inStr = false;
      } else if (ch === '"') inStr = true;
      else if (ch === "[" || ch === "{") depth += 1;
      else if (ch === "]" || ch === "}") {
        if (depth === 0) break;
        depth -= 1;
      } else if (ch === "," && depth === 0) break;
      i += 1;
    }
    out[key.value] = body.slice(start, i).trim();
  }
  return out;
};

/**
 * 提取流式 JSON 中的对象数组（如 code_locations）。
 * 末尾未完成的条目也会返回（partial=true），以便代码块边生成边显示。
 */
export const extractObjectArray = (raw: string, field: string): StreamCodeLocation[] => {
  const m = raw.match(new RegExp(`"${field}"\\s*:\\s*\\[`));
  if (!m || m.index === undefined) return [];
  let i = m.index + m[0].length;
  const out: StreamCodeLocation[] = [];
  while (i < raw.length) {
    const ch = raw[i];
    if (ch === " " || ch === "\n" || ch === "\r" || ch === "\t" || ch === ",") {
      i += 1;
      continue;
    }
    if (ch === "]") break;
    if (ch !== "{") break;

    // 找到该对象的结束位置（字符串内的括号不算）
    let depth = 0;
    let inStr = false;
    let esc = false;
    let closed = false;
    let end = raw.length;
    for (let j = i; j < raw.length; j++) {
      const c = raw[j];
      if (inStr) {
        if (esc) esc = false;
        else if (c === "\\") esc = true;
        else if (c === '"') inStr = false;
        continue;
      }
      if (c === '"') inStr = true;
      else if (c === "{") depth += 1;
      else if (c === "}") {
        depth -= 1;
        if (depth === 0) {
          closed = true;
          end = j + 1;
          break;
        }
      }
    }

    const fields = parseObjectFields(raw.slice(i + 1, closed ? end - 1 : raw.length));
    const loc: StreamCodeLocation = {
      file: fields.file || "",
      line_start: Number(fields.line_start) || 0,
      line_end: Number(fields.line_end) || 0,
      snippet: fields.snippet || "",
      explanation: fields.explanation || "",
      partial: !closed,
    };
    if (loc.file || loc.snippet || loc.explanation) out.push(loc);
    if (!closed) break;
    i = end;
  }
  return out;
};

// 统一入口：把累积的流式文本解析成可渲染对象。缺失字段一律给空值，
// 调用方不需要判 undefined（渲染层也因此不会崩）。
export const parseStreamAnswer = (raw: string): StreamAnswer => ({
  answerType: extractStringField(raw, "answer_type"),
  summary: extractStringField(raw, "summary"),
  reasons: extractStringArray(raw, "reasons"),
  codeLocations: extractObjectArray(raw, "code_locations"),
  conditions: extractStringField(raw, "conditions"),
  uncertainties: extractStringArray(raw, "uncertainties"),
});
