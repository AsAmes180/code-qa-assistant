// 测试用例批量导入：前端解析校验 JSON，确认目标项目后落库。
// 解析后的用例先存着，导入成功后由调用方决定如何刷新列表（onImported）。
import { useState } from "react";
import { message } from "antd";
import { importTestCasesApi } from "../api";

export interface ImportCase {
  title?: string;
  content: string;
  branch?: string;
  expect?: Record<string, unknown>;
  enabled?: boolean;
}

export function useImportCases(onImported: () => void) {
  const [importOpen, setImportOpen] = useState(false);
  const [importProject, setImportProject] = useState<number | undefined>(undefined);
  const [importCases, setImportCases] = useState<ImportCase[]>([]);
  const [importFileName, setImportFileName] = useState("");
  const [importing, setImporting] = useState(false);

  // 打开导入弹窗：默认沿用当前筛选的项目，清掉上一次残留
  const openImport = (defaultProject?: number) => {
    setImportProject(defaultProject);
    setImportCases([]);
    setImportFileName("");
    setImportOpen(true);
  };

  // 导入文件只在前端解析校验，落库统一走 /test-cases/import
  const parseImportFile = (file: File) => {
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const raw = JSON.parse(String(reader.result || ""));
        const arr = Array.isArray(raw) ? raw : raw?.cases;
        if (!Array.isArray(arr)) throw new Error("缺少 cases 数组");
        const valid = arr.filter(
          (c: unknown): c is ImportCase =>
            !!c && typeof c === "object" &&
            typeof (c as ImportCase).content === "string" &&
            !!(c as ImportCase).content.trim(),
        );
        if (!valid.length) throw new Error("没有可用用例（content 为空）");
        if (valid.length > 500) {
          message.error("单次最多导入 500 条，请拆分文件");
          return;
        }
        setImportCases(valid);
        setImportFileName(file.name);
        if (valid.length < arr.length) {
          message.warning(`已忽略 ${arr.length - valid.length} 条缺少问题原文的条目`);
        }
      } catch (e: unknown) {
        const errMsg = e instanceof Error ? e.message : "";
        message.error(`解析失败：${errMsg || "不是合法的 JSON"}`);
        setImportCases([]);
        setImportFileName("");
      }
    };
    reader.readAsText(file);
  };

  const doImport = async () => {
    if (!importProject) { message.warning("请选择导入到哪个项目"); return; }
    if (!importCases.length) { message.warning("请先选择 JSON 文件"); return; }
    setImporting(true);
    try {
      const { data } = await importTestCasesApi({
        project_id: importProject, cases: importCases, skip_existing: true,
      });
      message.success(
        `导入完成：新增 ${data.created} 条，跳过重复 ${data.skipped} 条`
        + `（项目：${data.project_name}）`,
      );
      setImportOpen(false);
      setImportCases([]);
      setImportFileName("");
      onImported();
    } catch { /* 拦截器已提示 */ } finally {
      setImporting(false);
    }
  };

  return {
    importOpen, setImportOpen, importProject, setImportProject,
    importCases, importFileName, importing,
    openImport, parseImportFile, doImport,
  };
}
