"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, message } from "@/lib/api/client";

// 调用组件以资源 ID 作为 key 隔离列表生命周期；path 在该生命周期内固定。
// offset 按服务端返回条数推进，不能用去重后的可见条数代替。
export default function usePagedList<T extends { id: string }>(path: string) {
  const [rows, setRows] = useState<T[]>([]);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [hasMore, setHasMore] = useState(true);
  const [error, setError] = useState("");
  const [batchSize, setBatchSize] = useState(100);
  const state = useRef({ rows: [] as T[], offset: 0, hasMore: true });
  const size = useRef(batchSize);
  size.current = batchSize;
  const operation = useRef<{ work: Promise<T[]>; background: boolean } | null>(
    null,
  );
  const controller = useRef<AbortController | null>(null);
  const live = useRef(true);
  useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
      controller.current?.abort();
    };
  }, [path]);

  const request = useCallback(
    (refresh: boolean, findId?: string, background = false): Promise<T[]> => {
      if (operation.current) {
        // 写入后的刷新必须等追加结束，再重新读取，不能复用写入前的响应。
        // 用户也可在静默刷新期间继续追加，需要在刷新后按新的 offset 读取。
        const { work } = operation.current;
        return refresh || operation.current.background
          ? work
              .catch(() => [])
              .then(() => request(refresh, findId, background))
          : work;
      }
      if (!live.current) return Promise.resolve(state.current.rows);
      if (!refresh && !state.current.hasMore)
        return Promise.resolve(state.current.rows);
      const abort = new AbortController();
      controller.current = abort;
      if (!background) {
        setLoading(true);
        setError("");
      }
      const work = (async () => {
        const previous = state.current;
        let offset = refresh ? 0 : previous.offset;
        let merged = refresh ? ([] as T[]) : [...previous.rows];
        let more = true;
        const target = refresh
          ? Math.max(previous.offset, size.current)
          : offset + size.current;
        try {
          do {
            const limit = refresh || findId ? 100 : size.current;
            const page = await api<T[]>(
              path +
                (path.includes("?") ? "&" : "?") +
                "limit=" +
                limit +
                "&offset=" +
                offset,
              { signal: abort.signal },
            );
            offset += page.length;
            more = page.length === limit;
            const unique = new Map(merged.map((row) => [row.id, row]));
            page.forEach((row) => unique.set(row.id, row));
            merged = [...unique.values()];
          } while (
            more &&
            (findId
              ? !merged.some((row) => row.id === findId)
              : offset < target)
          );
          if (live.current && !abort.signal.aborted) {
            state.current = { rows: merged, offset, hasMore: more };
            setRows(merged);
            setHasMore(more);
            setLoaded(true);
            if (background) setError("");
          }
          return merged;
        } catch (error) {
          if (!abort.signal.aborted && live.current) {
            if (!background)
              setError(
                error instanceof TypeError
                  ? "连接失败，请重试加载。"
                  : message(error),
              );
            throw error;
          }
          return previous.rows;
        } finally {
          if (!background && live.current && !abort.signal.aborted)
            setLoading(false);
          operation.current = null;
        }
      })();
      operation.current = { work, background };
      return work;
    },
    [path],
  );
  const reload = useCallback(
    (options?: { background?: boolean }) =>
      request(true, undefined, options?.background),
    [request],
  );
  const more = useCallback(() => request(false), [request]);
  const ensure = useCallback(
    async (id: string) => {
      while (live.current && operation.current) {
        const { work, background } = operation.current;
        const signal = controller.current?.signal;
        try {
          await work;
        } catch (error) {
          if (
            !background ||
            !(error instanceof ApiError
              ? error.status >= 500
              : error instanceof TypeError)
          ) {
            throw error;
          }
        }
        if (signal?.aborted) return state.current.rows;
      }
      return state.current.rows.some((row) => row.id === id)
        ? state.current.rows
        : request(false, id);
    },
    [request],
  );
  const update = useCallback((row: T) => {
    const updated = state.current.rows.map((item) =>
      item.id === row.id ? row : item,
    );
    state.current.rows = updated;
    setRows(updated);
  }, []);
  return {
    rows,
    loading,
    loaded,
    hasMore,
    error,
    batchSize,
    setBatchSize,
    reload,
    more,
    ensure,
    update,
  };
}
