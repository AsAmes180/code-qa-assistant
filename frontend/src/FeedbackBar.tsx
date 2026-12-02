// 提问反馈条（bad case 用户标注入口）：渲染在已完成分析轮的结论卡片下方。
//
// 交互：
// - 「有帮助」一键提交；「部分正确 / 有误」弹窗补充原因多选 + 备注（可只填备注）；
// - 已反馈过则显示当前结论与「修改反馈」，重复提交覆盖（后端一题一条，幂等）；
// - 测试集跑批生成的提问（source=test）不显示反馈条——它的成绩在跑批结果里评。

import { useEffect, useState } from "react";
import {
  Button, Checkbox, Input, Modal, Space, Tag, Tooltip, Typography, message,
} from "antd";
import {
  LikeOutlined, LikeFilled, DislikeOutlined, DislikeFilled,
  EditOutlined,
} from "@ant-design/icons";
import { FeedbackData, Question, getFeedbackApi, setFeedbackApi } from "./api";

const { Text } = Typography;

// 原因多选（与后端/设计文档一致；后端只存字符串数组，改文案不用迁移）
const REASON_TAGS = [
  "结论错误",
  "代码位置不对",
  "引用了不存在的代码",
  "没找到相关逻辑",
  "答非所问",
  "其他",
];

const VERDICT_LABEL: Record<string, string> = {
  good: "有帮助",
  partial: "部分正确",
  bad: "有误",
};
const VERDICT_COLOR: Record<string, string> = {
  good: "green",
  partial: "gold",
  bad: "red",
};

export default function FeedbackBar({ q }: { q: Question }) {
  // 测试轮次与未完成轮次不出反馈条
  if (q.source === "test" || q.status !== "done") return null;
  return <Inner q={q} />;
}

function Inner({ q }: { q: Question }) {
  const [fb, setFb] = useState<FeedbackData | null>(null);
  // null = 尚未选择档位（按钮态）；good/partial/bad = 待提交或弹窗中
  const [picking, setPicking] = useState<string | null>(null);
  const [tags, setTags] = useState<string[]>([]);
  const [comment, setComment] = useState("");
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    let alive = true;
    getFeedbackApi(q.id)
      .then(({ data }) => {
        if (alive && data) {
          setFb(data);
          setTags(data.reason_tags || []);
          setComment(data.comment || "");
        }
      })
      .catch(() => undefined); // 反馈拉取失败静默：不能因为次要接口挡住结论展示
    return () => {
      alive = false;
    };
  }, [q.id]);

  const submit = async (verdict: string, nextTags: string[], nextComment: string) => {
    setSubmitting(true);
    try {
      const { data } = await setFeedbackApi(q.id, {
        verdict,
        reason_tags: verdict === "good" ? [] : nextTags,
        comment: nextComment,
      });
      setFb(data);
      setPicking(null);
      message.success("反馈已提交，谢谢");
    } catch {
      /* 拦截器已提示 */
    } finally {
      setSubmitting(false);
    }
  };

  // 已反馈态：结论标签 + 修改按钮（不再渲染按钮组，避免视觉噪音）
  if (fb && picking === null) {
    return (
      <div style={{ marginTop: 8, display: "flex", alignItems: "center", gap: 8 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>你的反馈：</Text>
        <Tag color={VERDICT_COLOR[fb.verdict]} style={{ marginRight: 0 }}>
          {VERDICT_LABEL[fb.verdict]}
        </Tag>
        {fb.reason_tags?.length > 0 && (
          <Tooltip title={fb.reason_tags.join("、")}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              原因：{fb.reason_tags.slice(0, 2).join("、")}
              {fb.reason_tags.length > 2 ? "…" : ""}
            </Text>
          </Tooltip>
        )}
        <Button
          size="small" type="link" style={{ padding: 0, fontSize: 12 }}
          icon={<EditOutlined />}
          onClick={() => setPicking(fb.verdict)}
        >
          修改
        </Button>
      </div>
    );
  }

  // 按钮态：三个档位。有帮助直接提交；另外两档弹窗补充原因。
  if (picking === null) {
    return (
      <div style={{ marginTop: 8, display: "flex", alignItems: "center", gap: 4 }}>
        <Text type="secondary" style={{ fontSize: 12, marginRight: 4 }}>
          这个结论准确吗？
        </Text>
        <Button
          size="small" type="text"
          icon={fb?.verdict === "good" ? <LikeFilled /> : <LikeOutlined />}
          onClick={() => submit("good", [], "")}
        >
          有帮助
        </Button>
        <Button size="small" type="text" onClick={() => setPicking("partial")}>
          部分正确
        </Button>
        <Button
          size="small" type="text"
          icon={fb?.verdict === "bad" ? <DislikeFilled /> : <DislikeOutlined />}
          onClick={() => setPicking("bad")}
        >
          有误
        </Button>
      </div>
    );
  }

  // 弹窗态：原因多选 + 备注（partial/bad 共用，verdict 由入口决定）
  return (
    <Modal
      open
      title={picking === "bad" ? "反馈：结论有误" : "反馈：部分正确"}
      okText="提交反馈"
      cancelText="取消"
      confirmLoading={submitting}
      onCancel={() => setPicking(null)}
      onOk={() => submit(picking, tags, comment)}
    >
      <Space direction="vertical" style={{ width: "100%" }} size={12}>
        <div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            哪些方面有问题（可多选，也可只写备注）：
          </Text>
          <div style={{ marginTop: 8 }}>
            <Checkbox.Group
              options={REASON_TAGS}
              value={tags}
              onChange={(v) => setTags(v as string[])}
            />
          </div>
        </div>
        <Input.TextArea
          rows={3}
          maxLength={2000}
          placeholder="补充说明（可选）：期望的正确结论 / 实际的代码位置…"
          value={comment}
          onChange={(e) => setComment(e.target.value)}
        />
        <Text type="secondary" style={{ fontSize: 12 }}>
          反馈会进入管理端坏例清单，可被管理员转为测试用例用于回归验证。
        </Text>
      </Space>
    </Modal>
  );
}
