/**
 * 流式结论增量解析的单元测试。
 *
 * 被测对象是手写的"半截 JSON"解析器：模型的输出随时可能停在任意位置，
 * 这里覆盖的是"停在各种位置时能否给出稳定、不崩的结果"。
 * 每个 describe 对应一个导出函数，用例按输入形态分组。
 */
import { describe, expect, it } from "vitest";
import {
  extractObjectArray,
  extractStringArray,
  extractStringField,
  parseStreamAnswer,
  readJsonString,
} from "../streamAnswer";

describe("readJsonString", () => {
  it("读到闭合引号时返回完整内容并报告 closed", () => {
    const raw = 'abc"hello"rest';
    const r = readJsonString(raw, 3); // 指向开引号
    expect(r.value).toBe("hello");
    expect(r.closed).toBe(true);
    expect(r.end).toBe(10); // 停在闭引号之后
  });

  it("字符串未闭合时返回已到达的部分且 closed=false", () => {
    const r = readJsonString('"尚未结束', 0);
    expect(r.value).toBe("尚未结束");
    expect(r.closed).toBe(false);
    expect(r.end).toBe(raw_len('"尚未结束'));
  });

  it("解析 \\n \\t \\r 转义", () => {
    const r = readJsonString('"a\\nb\\tc\\rd"', 0);
    expect(r.value).toBe("a\nb\tc\rd");
    expect(r.closed).toBe(true);
  });

  it("解析 \\\" \\\\ \\/ 转义", () => {
    const r = readJsonString('"he said \\"hi\\" \\\\ end\\/"', 0);
    expect(r.value).toBe('he said "hi" \\ end/');
  });

  it("解析 \\uXXXX 为对应字符（中文）", () => {
    const r = readJsonString('"\\u4e2d\\u6587"', 0);
    expect(r.value).toBe("中文");
  });

  it("\\u 后不足 4 位时视为未完成，返回已到达部分", () => {
    const r = readJsonString('"\\u4e"', 0);
    expect(r.value).toBe("");
    expect(r.closed).toBe(false);
  });

  it("结尾是孤立反斜杠时不越界、按未完成处理", () => {
    const r = readJsonString('"abc\\', 0);
    expect(r.value).toBe("abc");
    expect(r.closed).toBe(false);
  });

  it("未知转义按去掉反斜杠处理", () => {
    const r = readJsonString('"a\\qb"', 0);
    expect(r.value).toBe("aqb");
  });
});

// 小工具：让断言里的长度计算可读
function raw_len(s: string) {
  return s.length;
}

describe("extractStringField", () => {
  it("取出已完成字段", () => {
    const raw = '{"answer_type": "analysis", "summary": "结论"}';
    expect(extractStringField(raw, "summary")).toBe("结论");
  });

  it("字段值未闭合时返回已到达的部分", () => {
    const raw = '{"summary": "正在生成';
    expect(extractStringField(raw, "summary")).toBe("正在生成");
  });

  it("字段不存在时返回空串", () => {
    expect(extractStringField('{"summary": "x"}', "conditions")).toBe("");
  });

  it("字段名是另一个字段的子串时不误命中", () => {
    // "cond" 不应命中 "conditions"
    const raw = '{"conditions": "只有管理员可见"}';
    expect(extractStringField(raw, "cond")).toBe("");
  });

  it("冒号与引号之间允许空白", () => {
    expect(extractStringField('{"summary" :   "x"}', "summary")).toBe("x");
  });
});

describe("extractStringArray", () => {
  it("只返回已闭合的条目", () => {
    const raw = '{"reasons": ["第一条", "第二条", "第三条未闭';
    expect(extractStringArray(raw, "reasons")).toEqual(["第一条", "第二条"]);
  });

  it("数组闭合后忽略后续字段", () => {
    const raw = '{"reasons": ["a"], "uncertainties": ["b"]}';
    expect(extractStringArray(raw, "reasons")).toEqual(["a"]);
  });

  it("空数组返回空列表", () => {
    expect(extractStringArray('{"reasons": []}', "reasons")).toEqual([]);
  });

  it("字段缺失返回空列表", () => {
    expect(extractStringArray('{"summary": "x"}', "reasons")).toEqual([]);
  });

  it("数组元素跨行、带缩进时仍能解析", () => {
    const raw = '{"reasons": [\n  "第一",\n  "第二"\n]}';
    expect(extractStringArray(raw, "reasons")).toEqual(["第一", "第二"]);
  });
});

describe("extractObjectArray", () => {
  it("已闭合的对象不带 partial 标记", () => {
    const raw =
      '{"code_locations": [{"file": "a.py", "line_start": 3, "line_end": 5, ' +
      '"snippet": "x = 1", "explanation": "赋值"}]}';
    const out = extractObjectArray(raw, "code_locations");
    expect(out).toHaveLength(1);
    expect(out[0]).toMatchObject({
      file: "a.py",
      line_start: 3,
      line_end: 5,
      snippet: "x = 1",
      explanation: "赋值",
      partial: false,
    });
  });

  it("末尾未闭合的对象也返回，但标 partial", () => {
    const raw = '{"code_locations": [{"file": "b.py", "line_start": 10';
    const out = extractObjectArray(raw, "code_locations");
    expect(out).toHaveLength(1);
    expect(out[0]).toMatchObject({ file: "b.py", line_start: 10, partial: true });
  });

  it("行号为非数字时按 0 处理，不产生 NaN", () => {
    const raw = '{"code_locations": [{"file": "c.py", "line_start": "", "line_end": null}]}';
    const out = extractObjectArray(raw, "code_locations");
    expect(out[0].line_start).toBe(0);
    expect(out[0].line_end).toBe(0);
  });

  it("字符串里的花括号不影响对象边界判断", () => {
    const raw =
      '{"code_locations": [{"file": "d.py", "snippet": "if (a) { b(); }"}]}';
    const out = extractObjectArray(raw, "code_locations");
    expect(out).toHaveLength(1);
    expect(out[0].snippet).toBe("if (a) { b(); }");
    expect(out[0].partial).toBe(false);
  });

  it("空对象的条目不显示（避免出现空白代码块）", () => {
    const raw = '{"code_locations": [{}, {"file": "e.py"}]}';
    const out = extractObjectArray(raw, "code_locations");
    expect(out).toHaveLength(1);
    expect(out[0].file).toBe("e.py");
  });
});

describe("parseStreamAnswer", () => {
  it("完整 JSON 解析出全部字段", () => {
    const raw = JSON.stringify({
      answer_type: "analysis",
      summary: "原因在于权限校验",
      reasons: ["用户角色不足"],
      code_locations: [
        { file: "auth.py", line_start: 10, line_end: 12, snippet: "if", explanation: "判断" },
      ],
      conditions: "仅管理员",
      uncertainties: ["未确认缓存层"],
    });
    const parsed = parseStreamAnswer(raw);
    expect(parsed.answerType).toBe("analysis");
    expect(parsed.summary).toBe("原因在于权限校验");
    expect(parsed.reasons).toEqual(["用户角色不足"]);
    expect(parsed.codeLocations).toHaveLength(1);
    expect(parsed.conditions).toBe("仅管理员");
    expect(parsed.uncertainties).toEqual(["未确认缓存层"]);
  });

  it("空输入返回全空结构，不抛异常", () => {
    const parsed = parseStreamAnswer("");
    expect(parsed).toEqual({
      answerType: "",
      summary: "",
      reasons: [],
      codeLocations: [],
      conditions: "",
      uncertainties: [],
    });
  });

  it("只输出一半时仍能取出已确定部分", () => {
    const raw =
      '{"answer_type":"analysis","summary":"权限不足导致按钮置灰","reasons":["角色不是管理员"],' +
      '"code_locations":[{"file":"Auth.ts","line_start":42';
    const parsed = parseStreamAnswer(raw);
    expect(parsed.summary).toBe("权限不足导致按钮置灰");
    expect(parsed.reasons).toEqual(["角色不是管理员"]);
    expect(parsed.codeLocations[0]).toMatchObject({ file: "Auth.ts", line_start: 42, partial: true });
  });

  it("含转义换行的结论不会截断", () => {
    const raw = '{"summary":"第一行\\n第二行"}';
    expect(parseStreamAnswer(raw).summary).toBe("第一行\n第二行");
  });

  it("非法结构（数组开头）返回空结构而非报错", () => {
    expect(parseStreamAnswer("[1,2,3]").summary).toBe("");
  });
});
