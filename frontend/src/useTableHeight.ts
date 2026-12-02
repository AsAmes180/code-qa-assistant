// 表格高度自适应：让表格在自己的容器里滚动，而不是把整页撑长。
//
// 做法：测量容器顶部到视口底部的可用高度，减去表头/分页器占位（reserved）与底部留白，
// 把结果作为 Table 的 scroll.y。首帧测量后延迟 60ms 再算一次，
// 因为字体加载会改变布局，首帧拿到的高度常常偏大（表格随后出现双滚动条）。

import { useEffect, useRef, useState } from "react";

/**
 * 让表格在自身容器内滚动，而不是把整页撑高。
 *
 * 返回 [ref, height]：把 ref 挂到表格外层 div，height 传给 Table 的 scroll.y。
 * height 为 undefined 时不启用滚动（首帧测量前）。
 *
 * @param reserved 表格内除数据区以外的占位高度（表头 + 分页器 + 卡片留白）
 * @param bottomGap 距离内容区底部的留白
 */
export function useTableHeight(reserved = 160, bottomGap = 12) {
  const ref = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState<number>();

  useEffect(() => {
    const calc = () => {
      const el = ref.current;
      if (!el) return;
      const top = el.getBoundingClientRect().top;
      const avail = window.innerHeight - top - reserved - bottomGap;
      setHeight(Math.max(160, Math.floor(avail)));
    };
    calc();
    // 字体/布局稳定后再算一次，避免首帧取到未完成排版的坐标
    const timer = window.setTimeout(calc, 60);
    window.addEventListener("resize", calc);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("resize", calc);
    };
  }, [reserved, bottomGap]);

  return [ref, height] as const;
}
