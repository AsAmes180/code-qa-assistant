// free-tag 输入：回车/失焦成标签，用于关键词、文件路径等 free-form 期望值。
import { useState } from "react";
import { Select } from "antd";

/** free-tag 输入：回车/失焦成一个标签，常用于关键词、文件路径 */
export function TagInput(props: {
  value?: string[];
  onChange?: (v: string[]) => void;
  placeholder?: string;
}) {
  const [text, setText] = useState("");
  const add = () => {
    const v = text.trim();
    if (v && !(props.value || []).includes(v)) {
      props.onChange?.([...(props.value || []), v]);
    }
    setText("");
  };
  return (
    <Select
      mode="tags"
      style={{ width: "100%" }}
      value={props.value || []}
      placeholder={props.placeholder}
      open={false}
      suffixIcon={null}
      onChange={(v) => props.onChange?.(v as string[])}
      onSearch={setText}
      searchValue={text}
      onBlur={add}
    />
  );
}

export default TagInput;
