// 跑批记录列表的加载与进度轮询：有执行中的跑批时每 5s 刷新，卸载时清理定时器。
import { useCallback, useEffect, useRef, useState } from "react";
import { Paged, TestRunData, testRunsApi } from "../api";

export function useTestRunPolling() {
  const [runs, setRuns] = useState<Paged<TestRunData> | null>(null);
  const [runsLoading, setRunsLoading] = useState(false);
  const pollRef = useRef<number | null>(null);

  const loadRuns = useCallback(async () => {
    setRunsLoading(true);
    try {
      const { data } = await testRunsApi({ page_size: 50 });
      setRuns(data);
      // 有执行中的跑批 → 5s 后刷新（清掉旧定时器，避免切页签后堆积）
      if (data.active && pollRef.current === null) {
        pollRef.current = window.setTimeout(() => {
          pollRef.current = null;
          loadRuns();
        }, 5000);
      }
    } finally {
      setRunsLoading(false);
    }
  }, []);

  useEffect(() => {
    loadRuns();
    return () => {
      if (pollRef.current !== null) {
        window.clearTimeout(pollRef.current);
        pollRef.current = null;
      }
    };
  }, [loadRuns]);

  return { runs, runsLoading, loadRuns };
}
