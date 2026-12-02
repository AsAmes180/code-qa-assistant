// 截图附件：上传、数量/大小校验、粘贴入口。
// 切会话时由主组件调用 resetForSwitch 清空，避免上一会话的图跟着发到新问题。
import { useCallback, useRef, useState } from "react";
import { message } from "antd";
import { Attachment, uploadAttachmentApi } from "../api";
import { MAX_SHOTS } from "../components/chat/shared";

export function useAttachments() {
  const [shots, setShots] = useState<Attachment[]>([]);
  const [uploading, setUploading] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const shotsRef = useRef<Attachment[]>([]);
  shotsRef.current = shots;

  const addFiles = useCallback(async (files: File[] | FileList) => {
    const list = Array.from(files).filter((f) => f.type.startsWith("image/"));
    if (!list.length) return;
    const room = MAX_SHOTS - shotsRef.current.length;
    if (room <= 0) {
      message.warning(`单次最多附 ${MAX_SHOTS} 张截图`);
      return;
    }
    if (list.length > room) message.warning(`单次最多附 ${MAX_SHOTS} 张截图，多余的已忽略`);
    setUploading(true);
    try {
      for (const f of list.slice(0, room)) {
        if (f.size > 6 * 1024 * 1024) {
          message.error(`${f.name} 超过 6MB，请压缩后再上传`);
          continue;
        }
        const { data } = await uploadAttachmentApi(f);
        setShots((prev) => (prev.length >= MAX_SHOTS ? prev : [...prev, data]));
      }
    } catch { /* 拦截器已提示 */ } finally { setUploading(false); }
  }, []);

  // 粘贴截图（Ctrl+V）：工程人员最常用的方式
  const onPaste = (e: React.ClipboardEvent) => {
    const items = Array.from(e.clipboardData?.items || []);
    const files = items
      .filter((it) => it.kind === "file" && it.type.startsWith("image/"))
      .map((it) => it.getAsFile())
      .filter((f): f is File => Boolean(f));
    if (files.length) {
      e.preventDefault();
      addFiles(files);
    }
  };

  const resetForSwitch = useCallback(() => { setShots([]); }, []);

  return {
    shots, setShots, uploading, fileRef, addFiles, onPaste,
    resetForSwitch, resetAttachments: resetForSwitch,
  };
}
