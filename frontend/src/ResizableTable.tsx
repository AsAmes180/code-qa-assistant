// 全站统一表格组件：表头列宽可拖拽 + 截断单元格悬停显示全文。
//
// 为什么自己封装而不是直接用 antd Table：
// - antd 不支持列宽拖拽，需要 react-resizable 包一层表头；
// - 默认 ellipsis 只会给原生 title（样式丑、延迟长），这里统一换成 antd Tooltip，
//   且只在「真的溢出」时才弹（对比 scrollWidth/clientWidth），避免短文本也弹提示。
//
// 用法：把 <Table> 换成 <ResizableTable>，其余 props 不变。
// 注意：首次挂载会测量容器宽度并按各列比例分配，因此表格需要在可见容器内渲染；
// 嵌套表（展开行里再放表）测量时要排除展开行里的表头，否则列宽会被算歪。

import React, { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Table, Tooltip } from "antd";
import type { TableProps } from "antd";
import { Resizable } from "react-resizable";
import type { ResizeCallbackData } from "react-resizable";

const MIN_WIDTH = 60;
const MAX_WIDTH = 1600;
// 贴合容器时的安全余量：高 DPI 下浏览器会把列宽吸附到物理像素，
// 多列舍入误差累积可能让列宽合计比容器宽 1~2px 而冒出滚动条；
// antd 的 min-width:100% 会把表格重新撑满容器，所以这点余量不留空隙。
const FIT_SLACK = 2;

type ResizableTitleProps = React.ThHTMLAttributes<HTMLTableCellElement> & {
  width?: number;
  onResize?: (e: React.SyntheticEvent, data: ResizeCallbackData) => void;
  onResizeStart?: () => void;
};

/** 可拖拽表头单元格：右边界一条热区，横向拖动改列宽（react-resizable 驱动） */
// 未传 width/onResize 的表头直接渲染原生 th —— 让「不需要拖拽」的列（如展开图标列）行为不变。
function ResizableTitle({ width, onResize, onResizeStart, ...rest }: ResizableTitleProps) {
  if (!width || !onResize) return <th {...rest} />;
  return (
    <Resizable
      width={width}
      height={0}
      axis="x"
      resizeHandles={["e"]}
      minConstraints={[MIN_WIDTH, 0]}
      maxConstraints={[MAX_WIDTH, 0]}
      handle={
        <span className="rt-handle" onClick={(e) => e.stopPropagation()}>
          <i className="rt-handle-bar" />
        </span>
      }
      onResizeStart={onResizeStart}
      onResize={onResize}
    >
      <th {...rest} />
    </Resizable>
  );
}

/**
 * 正文单元格：内容溢出被截断时，用 antd Tooltip 展示完整文本。
 *
 * - 悬停时对比 scrollWidth/scrollHeight 与可视区，只在真的截断时弹提示；
 * - 提示内容取单元格 textContent，对自定义 render（标签+文字等）同样生效；
 * - 吞掉 antd ellipsis 列自带的浏览器原生 title，避免与 Tooltip 双重提示；
 * - 跳过展开行容器单元格（整块嵌套内容不适合做 tooltip）。
 */
function TipCell(props: React.TdHTMLAttributes<HTMLTableCellElement>) {
  const ref = useRef<HTMLTableCellElement>(null);
  const [tip, setTip] = useState("");
  const { title: nativeTitle, onMouseEnter, onMouseLeave, ...rest } = props;
  const measure = () => {
    const el = ref.current;
    if (!el || el.parentElement?.classList.contains("ant-table-expanded-row")) return;
    const text = (el.textContent || "").trim();
    const clipped =
      !!text &&
      (el.scrollWidth - el.clientWidth > 1 || el.scrollHeight - el.clientHeight > 1);
    setTip(clipped ? text : "");
  };
  return (
    <Tooltip
      title={tip}
      open={!!tip}
      placement="topLeft"
      mouseEnterDelay={0.2}
      overlayStyle={{ maxWidth: 480 }}
    >
      <td
        ref={ref}
        {...rest}
        onMouseEnter={(e) => { onMouseEnter?.(e); measure(); }}
        onMouseLeave={(e) => { setTip(""); onMouseLeave?.(e); }}
      />
    </Tooltip>
  );
}

/**
 * 支持拖动表头调整列宽的 Table（基于 react-resizable）。
 *
 * - 光标移到表头列右边界变 col-resize，左右拖动即可改列宽；
 * - 列宽只存在组件状态里：**刷新页面即恢复默认**，无持久化；
 * - 首次渲染后按实际渲染宽度为各列定宽并切到 table-layout: fixed，
 *   避免 auto 布局下"拖不动/整表跳动"；
 * - 列宽合计贴合容器可用宽度（含纵向滚动条占位），所以**默认不出横向滚动条**；
 *   把列拖宽、合计超出容器后才出现，用户拖过之后不再自动压缩列宽；
 * - 正文单元格内容被截断时自动弹出 antd Tooltip 展示完整文本（见 TipCell）；
 * - 与原表格的 scroll（如分页/虚拟滚动高度 y）合并，不影响既有行为。
 *
 * 用法：把页面里的 <Table> 换成 <ResizableTable>，其余 props 不变。
 */
export default function ResizableTable<T extends object>(props: TableProps<T>) {
  const { columns: rawColumns, scroll, tableLayout, components, ...rest } = props;
  const wrapRef = useRef<HTMLDivElement>(null);
  const [widths, setWidths] = useState<Record<string, number> | null>(null);
  // 展开列/选择列等"前置列"的宽度（不在 columns 里，但占表宽）
  const [leadWidth, setLeadWidth] = useState(0);
  const measuredRef = useRef(false);
  // 用户手动拖过列宽后，不再自动按容器缩放（否则会和拖动过程抢宽度）
  const userResizedRef = useRef(false);

  const cols = (rawColumns || []) as any[];
  const keys = useMemo(
    () => cols.map((c, i) => String(c.key ?? c.dataIndex ?? i)),
    [rawColumns], // eslint-disable-line react-hooks/exhaustive-deps
  );

  /** 只取本表格（最外层）的滚动容器与 table，避免展开行里的嵌套表格污染测量 */
  const topTable = () => wrapRef.current?.querySelector("table") ?? null;
  /** 真正限制横向宽度的元素：有 scroll.y 时是表体，否则是内容区 */
  const scrollBox = () =>
    wrapRef.current?.querySelector<HTMLElement>(".ant-table-body") ??
    wrapRef.current?.querySelector<HTMLElement>(".ant-table-content") ??
    wrapRef.current;
  const boxWidth = () => scrollBox()?.clientWidth ?? 0;

  // 首次渲染后量一次真实列宽作为拖拽基准（量不到则等下次渲染重试）
  useLayoutEffect(() => {
    if (measuredRef.current || !cols.length) return;
    // 展开行里嵌套表格的 th 也是外层 table 的后代，必须排除，否则会量错列
    const ths = Array.from(topTable()?.querySelectorAll<HTMLElement>("thead > tr > th") ?? [])
      .filter((el) => !el.closest(".ant-table-expanded-row"));
    if (ths.length < cols.length) return;
    const offset = ths.length - cols.length;
    const next: Record<string, number> = {};
    let sum = 0;
    cols.forEach((_, i) => {
      const w = ths[offset + i].getBoundingClientRect().width;
      next[keys[i]] = w;
      sum += w;
    });
    // 前置列（展开图标列等）也要从可用宽度里扣掉
    const lead = ths
      .slice(0, offset)
      .reduce((s, el) => s + el.getBoundingClientRect().width, 0);
    // 容器隐藏（如弹窗未展开）时量到 0，放弃本次测量
    if (keys.some((k) => !next[k]) || !sum) return;
    measuredRef.current = true;
    // 等比贴合容器可用宽度：表格高度是异步量的，首帧可能还没有纵向滚动条，
    // 直接沿用测量值会让表体比可用宽度宽 8px，冒出一条横向滚动条。
    const avail = boxWidth() - lead - FIT_SLACK;
    if (avail > 0 && Math.abs(avail - sum) > 1) {
      const scale = avail / sum;
      keys.forEach((k) => {
        next[k] = Math.max(MIN_WIDTH, next[k] * scale);
      });
    }
    setLeadWidth(lead);
    setWidths(next);
  });

  // 容器宽度变化（纵向滚动条出现/消失、窗口缩放）后再贴合一次；用户拖过则不干预
  useLayoutEffect(() => {
    if (!widths || userResizedRef.current) return;
    const avail = boxWidth() - leadWidth - FIT_SLACK;
    if (avail <= 0) return;
    const sum = keys.reduce((s, k) => s + (widths[k] ?? MIN_WIDTH), 0);
    if (Math.abs(avail - sum) <= 1) return;
    const scale = avail / sum;
    setWidths((prev) => {
      if (!prev) return prev;
      const next: Record<string, number> = {};
      keys.forEach((k) => {
        next[k] = Math.max(MIN_WIDTH, (prev[k] ?? MIN_WIDTH) * scale);
      });
      return next;
    });
  });

  const handleResizeStart = useCallback(() => {
    userResizedRef.current = true;
  }, []);

  const handleResize = useCallback(
    (key: string) => (_e: React.SyntheticEvent, data: ResizeCallbackData) => {
      setWidths((prev) => ({ ...(prev || {}), [key]: Math.round(data.size.width) }));
    },
    [],
  );

  const columns = cols.map((c, i) => {
    const key = keys[i];
    const width = widths?.[key] ?? c.width;
    return {
      ...c,
      width,
      onHeaderCell: (col: any) => ({
        ...(c.onHeaderCell ? c.onHeaderCell(col) : null),
        width: widths?.[key] ?? col?.width,
        onResize: handleResize(key),
        onResizeStart: handleResizeStart,
      }),
    };
  });

  // 表宽取列宽合计（向下取整，避免半像素溢出）：
  // 合计没超容器时会被 antd 的 min-width:100% 撑满 → 不出横向滚动条；
  // 拖宽超出容器后表格随之变宽 → 横向滚动条按需出现。
  const scrollX = widths
    ? Math.max(
        1,
        Math.floor(keys.reduce((sum, k) => sum + (widths[k] ?? MIN_WIDTH), 0) + leadWidth) -
          FIT_SLACK,
      )
    : undefined;

  const bodyCell = (components?.body as { cell?: unknown } | undefined)?.cell ?? TipCell;
  return (
    <div ref={wrapRef} className="rt-wrap">
      <Table<T>
        {...rest}
        columns={columns}
        components={{
          ...(components || {}),
          header: { ...(components?.header || {}), cell: ResizableTitle },
          body: { ...(components?.body as object | undefined), cell: bodyCell } as any,
        }}
        tableLayout={widths ? "fixed" : tableLayout}
        scroll={widths && scrollX ? { ...(scroll || {}), x: scrollX } : scroll}
      />
    </div>
  );
}
