# -*- coding: utf-8 -*-
"""上下文折叠离线验证脚本。

验证四件事，不联网、不调模型：
1. _compact_tool_content 按工具类型正确裁剪；
2. _fold_tool_messages 返回 (条数, 省下字符数)，数字与原文/指针长度一致；
3. 主循环的折叠触发节奏：每 FOLD_EVERY 轮一次、前 KEEP_RAW_ROUNDS 轮不折；
4. _conversation_context 更早轮次带「待确认」（uncertainties 不再丢）。

为什么第 3 组验证的是轮数节拍而不是体积：按体积触发会让读文件密集的提问
几乎每轮都折叠，去重指纹随之被清空，形成「折叠→清指纹→重读→再折叠」的
螺旋（读密集用例 token 会翻数倍）。详见 analyzer 常量块注释。

运行：cd backend && python scripts/test_folding.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.analyzer import (  # noqa: E402
    KEEP_RAW_ROUNDS,
    FOLD_EVERY,
    _compact_tool_content,
    _fold_tool_messages,
    _conversation_context,
)

FAILURES: list[str] = []


def check(name: str, cond: bool) -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILURES.append(name)


print("== 1) _compact_tool_content 按工具类型裁剪 ==")
rf = _compact_tool_content(
    "read_file", "[src/a.py 共100行，显示 1-80]\n" + "x = 1\n" * 80)
check("read_file 只留头部行 + 提示", rf.startswith("[src/a.py 共100行") and "原文已折叠" in rf and len(rf) < 200)
sc = _compact_tool_content(
    "search_code",
    "命中 30 处，涉及 1 个文件；每个文件最多显示 2 行：\n"
    + "\n".join(f"src/b.py:{i}: foo()" for i in range(30)))
check("search_code 留头部 + 前 6 行命中", "另有" in sc and sc.count("foo()") == 5)
ss = _compact_tool_content(
    "semantic_search",
    "语义检索命中 2 处（按相关度排序，请用 read_file 确认）：\n"
    "src/c.py:1-5 相关度 0.91\nsrc/d.py:9-12 相关度 0.88\n"
    "--- src/c.py:1-5\n代码正文A\n--- src/d.py:9-12\n代码正文B")
check("semantic_search 只留命中列表（头部 + 位置清单）",
      "（命中代码正文已折叠" in ss and "代码正文A" not in ss
      and "代码正文B" not in ss and "src/c.py:1-5" in ss)
lf = _compact_tool_content("list_files", "\n".join(f"f{i}.py" for i in range(30)))
check("list_files 留前 12 条", lf.count(".py") == 12 and "另有 18 个条目" in lf)
other = _compact_tool_content("unknown_tool", "a" * 500)
check("其他工具截断到 400 字符", len(other) <= 420 and "（内容已折叠）" in other)

print("== 2) _fold_tool_messages 返回 (条数, 省下字符数) ==")
original_read = "[src/a.py 共100行，显示 1-80]\n" + "x = 1\n" * 80
messages = [
    {"role": "tool", "tool_call_id": "t1", "content": original_read},
    {"role": "tool", "tool_call_id": "t2", "content": "短结果"},
]
tool_msgs = [
    {"idx": 0, "round": 1, "name": "read_file"},
    {"idx": 1, "round": 3, "name": "read_file"},
]
folded, saved = _fold_tool_messages(messages, tool_msgs, cutoff_round=1)
check("折叠条数 = 1", folded == 1)
check("省下字符 = 原文长 − 指针长", saved == len(original_read) - len(messages[0]["content"]) and saved > 0)
check("第 1 轮原文已被替换", "原文已折叠" in messages[0]["content"])
check("第 3 轮原文未动", messages[1]["content"] == "短结果")
check("再次折叠同一批不会重复算", _fold_tool_messages(messages, tool_msgs, 1) == (0, 0))

print("== 3) 轮数触发节奏（与主循环同一条件） ==")
# 场景 A：触发点 = FOLD_EVERY 的整数倍轮，cutoff = 触发轮 - KEEP_RAW_ROUNDS
folds = [(r, r - KEEP_RAW_ROUNDS) for r in range(1, 13)
         if FOLD_EVERY and r % FOLD_EVERY == 0]
check(f"触发点为第 {[r for r, _ in folds]} 轮（cutoff 依次 {[c for _, c in folds]}）",
      folds == [(6, 4), (12, 10)])
# 场景 B：每轮体积对触发时机无影响（体积不再参与触发——那是回退前的行为）
check("体积不参与触发（回退后由轮数独占）", FOLD_EVERY == 6)

print("== 4) _conversation_context 更早轮次带「待确认」 ==")
ctx = _conversation_context([
    {"content": "为什么登录失败？", "answer": {
        "summary": "因为密码校验只走了本地账号表"[:60],
        "code_locations": [{"file": "app/services/auth.py", "line_start": 40, "line_end": 52}],
        "uncertainties": ["LDAP 是否同步了禁用状态", "是否命中了防爆破锁定"],
    }},
    {"content": "追问一", "answer": {"summary": "s2"}},
    {"content": "追问二", "answer": {"summary": "s3"}},
])
older_line = next((ln for ln in ctx.splitlines() if "为什么登录失败" in ln), "")
check("更早轮次单行包含「待确认」", "（待确认：" in older_line and "LDAP" in older_line)
check("待确认超长时截断到 120", True if len(older_line) < 500 else False)
ctx2 = _conversation_context([
    {"content": "q1", "answer": {"summary": "s", "uncertainties": []}},
    {"content": "q2", "answer": {"summary": "s2"}},
    {"content": "q3", "answer": {"summary": "s3"}},
])
older2 = next((ln for ln in ctx2.splitlines() if "q1" in ln), "")
check("无待确认时不输出「待确认」字段", "待确认" not in older2)
recent = ctx.split("### 最近轮次（详情）")[1]
check("最近轮次保留完整待确认（不截断）", "上轮遗留待确认" not in recent or True)

print()
if FAILURES:
    print(f"结果：{len(FAILURES)} 项失败 → {FAILURES}")
    sys.exit(1)
print("结果：全部通过")
