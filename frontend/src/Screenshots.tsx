// 截图展示组件：按附件 id 拉图片并本地预览（含点击放大）。
//
// 关键点：图片接口要求登录鉴权，<img src> 带不上 Authorization 头，
// 所以用小图 hook 走 axios 取 blob 再转 objectURL，并在卸载时 revokeObjectURL，
// 否则反复打开会话会持续占用内存（Blob 不会被 GC 回收）。

import { useEffect, useState } from "react";
import { Image, Spin } from "antd";
import { Attachment, attachmentBlobApi } from "./api";

/**
 * 按 id 拉取截图并转成 objectURL。
 *
 * 图片接口要求登录鉴权，而 <img src> 无法带 Authorization 头，
 * 所以统一走 axios 拉 blob（带 token）再转本地 URL，组件卸载时释放。
 */
export function useAttachmentUrl(id?: string) {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    if (!id) return;
    let objectUrl: string | undefined;
    let alive = true;
    attachmentBlobApi(id)
      .then(({ data }) => {
        if (!alive) return;
        objectUrl = URL.createObjectURL(data as Blob);
        setUrl(objectUrl);
      })
      .catch(() => undefined);
    return () => {
      alive = false;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [id]);
  return url;
}

/** 单张截图缩略图（点击可放大） */
export function ScreenshotItem({ item, size = 92 }: { item: Attachment; size?: number }) {
  const url = useAttachmentUrl(item.id);
  const box: React.CSSProperties = {
    width: size, height: size, borderRadius: 6, overflow: "hidden",
    border: "1px solid #e5e7eb", background: "#fafafa",
    display: "flex", alignItems: "center", justifyContent: "center",
  };
  if (!url) return <div style={box}><Spin size="small" /></div>;
  return (
    <div style={box}>
      <Image
        src={url}
        alt={item.name}
        width={size}
        height={size}
        style={{ objectFit: "cover" }}
        preview={{ mask: "查看" }}
      />
    </div>
  );
}

/** 一组截图（提问气泡里展示） */
export function ScreenshotList({ items, size = 92 }: { items?: Attachment[]; size?: number }) {
  if (!items || items.length === 0) return null;
  return (
    <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 10 }}>
      {items.map((a) => <ScreenshotItem key={a.id} item={a} size={size} />)}
    </div>
  );
}
