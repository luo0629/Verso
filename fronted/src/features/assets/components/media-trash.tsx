"use client";

import { type Ref, useImperativeHandle, useRef, useState } from "react";
import { Trash2, Undo2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { Notice } from "@/components/ui-kit";
import { api, message } from "@/lib/api/client";
import { assetTypeNames } from "@/features/canvas/nodes";

type Entry = {
  id: string;
  asset_id: string;
  version_id: string | null;
  version_no: number | null;
  name: string;
  asset_type: string;
  created_at: string;
};
type Props = { projectId: string; onChanged: () => Promise<unknown> | void };
const path = (id: string) => "/projects/" + id + "/media-trash";

export function RemoveMedia({
  projectId,
  kind = "version",
  id,
  name,
  onChanged,
  disabled = false,
}: Props & {
  kind?: "asset" | "version";
  id: string;
  name: string;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submitting = useRef(false);
  async function remove() {
    if (submitting.current || disabled) return;
    submitting.current = true;
    setBusy(true);
    setError("");
    try {
      await api<Entry>(path(projectId) + "/" + kind + "/" + id, {
        method: "POST",
      });
      setOpen(false);
      await onChanged();
    } catch (cause) {
      setError(message(cause));
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }
  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="ghost"
        className="text-muted-foreground hover:text-destructive"
        disabled={busy || disabled}
        onClick={() => {
          setError("");
          setOpen(true);
        }}
      >
        <Trash2 aria-hidden />
        移入回收站
      </Button>
      <Dialog
        open={open}
        onOpenChange={(value) => {
          if (!busy) setOpen(value);
        }}
      >
        <DialogContent>
          <DialogTitle>移入回收站？</DialogTitle>
          <DialogDescription className="break-words">
            「{name}」{kind === "asset" ? "及其全部版本" : ""}
            将从项目列表和画布移除。已有作品会保留引用，你可以从回收站恢复。
          </DialogDescription>
          {error && <Notice tone="error">{error}</Notice>}
          <div className="flex justify-end gap-2">
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => setOpen(false)}
            >
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={busy}
              onClick={() => void remove()}
            >
              {busy ? "正在移入…" : "确认移入"}
            </Button>
          </div>
        </DialogContent>
      </Dialog>
      {!open && error && <Notice tone="error">{error}</Notice>}
    </>
  );
}

type PurgePreview = {
  entry_count: number;
  file_count: number;
  reclaimable_bytes: number;
  retained_file_count: number;
};

type PurgeResult = {
  purged_entries: number;
  purged_files: number;
  reclaimed_bytes: number;
  retained_files: number;
};

function formatBytes(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
}

export type MediaTrashHandle = { open: () => void };

export function MediaTrash({
  projectId,
  onChanged,
  owner,
  actionRef,
  hideTrigger = false,
}: Props & {
  owner: boolean;
  actionRef?: Ref<MediaTrashHandle>;
  hideTrigger?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [busy, setBusy] = useState(false);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");
  const [purgePreview, setPurgePreview] = useState<PurgePreview | null>(null);
  const [notice, setNotice] = useState("");

  async function purge(confirmed: boolean) {
    if (!owner || busy || (confirmed && !purgePreview)) return;
    setBusy(true);
    setError("");
    const url = path(projectId) + "/purge";
    try {
      if (!confirmed) {
        setPurgePreview(await api<PurgePreview>(url, { cache: "no-store" }));
        return;
      }
      const res = await api<PurgeResult>(url, { method: "POST" });
      setEntries([]);
      setMore(false);
      setPurgePreview(null);
      setNotice(
        `已彻底清理 ${res.purged_entries} 项记录，删除 ${res.purged_files} 个文件，释放 ${formatBytes(res.reclaimed_bytes)} 空间。`,
      );
      await onChanged();
    } catch (cause) {
      setPurgePreview(null);
      setError(message(cause));
    } finally {
      setBusy(false);
    }
  }

  async function read(offset = 0) {
    setBusy(true);
    setError("");
    try {
      const page = await api<Entry[]>(
        path(projectId) + "?limit=30&offset=" + offset,
      );
      setEntries((previous) => (offset ? [...previous, ...page] : page));
      setMore(page.length === 30);
    } catch (cause) {
      setError(message(cause));
    } finally {
      setBusy(false);
    }
  }
  async function restore(entry: Entry) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await api(path(projectId) + "/" + entry.id, { method: "DELETE" });
      setEntries((list) => list.filter((item) => item.id !== entry.id));
      await onChanged();
    } catch (cause) {
      setError(message(cause));
    } finally {
      setBusy(false);
    }
  }

  function openDialog() {
    if (busy) return;
    setEntries([]);
    setNotice("");
    setPurgePreview(null);
    setMore(false);
    setOpen(true);
    void read();
  }
  useImperativeHandle(actionRef, () => ({ open: openDialog }));

  return (
    <>
      {!hideTrigger && (
        <Button variant="ghost" size="sm" disabled={busy} onClick={openDialog}>
          <Trash2 aria-hidden />
          回收站
        </Button>
      )}
      <Dialog
        open={open}
        onOpenChange={(value) => {
          if (!busy) setOpen(value);
        }}
      >
        <DialogContent>
          <DialogTitle>项目回收站</DialogTitle>
          <DialogDescription>
            回收站项目默认 7
            天后自动清理存储文件；恢复后会重新显示在原来的列表和画布中。
          </DialogDescription>
          {error && <Notice tone="error">{error}</Notice>}
          {notice && (
            <p role="status" className="text-sm text-success">
              {notice}
            </p>
          )}
          {owner &&
            entries.length > 0 &&
            (purgePreview ? (
              <section
                aria-label="确认彻底清空回收站"
                className="space-y-3 rounded-md border border-destructive/30 p-3 text-sm leading-6"
              >
                <p>{`将彻底清理回收站中的 ${purgePreview.entry_count} 项记录，并物理删除 ${purgePreview.file_count} 个存储文件（预计释放 ${formatBytes(purgePreview.reclaimable_bytes)} 空间）。删除后文件不可恢复，仅保留轻量历史记录。`}</p>
                {purgePreview.retained_file_count > 0 && (
                  <p className="text-muted-foreground">{`其中 ${purgePreview.retained_file_count} 个文件仍被时间线、成片或锁定资产引用，物理文件将保留。`}</p>
                )}
                <div className="flex flex-wrap justify-end gap-2">
                  <Button
                    variant="outline"
                    disabled={busy}
                    onClick={() => setPurgePreview(null)}
                  >
                    取消
                  </Button>
                  <Button
                    variant="destructive"
                    disabled={busy}
                    onClick={() => void purge(true)}
                  >
                    确认彻底删除文件
                  </Button>
                </div>
              </section>
            ) : (
              <div className="flex justify-end">
                <Button
                  variant="outline"
                  size="sm"
                  className="border-destructive/30 text-destructive hover:bg-destructive/5 hover:text-destructive"
                  disabled={busy}
                  onClick={() => void purge(false)}
                >
                  <Trash2 aria-hidden />
                  彻底清空回收站（释放空间）
                </Button>
              </div>
            ))}
          <div className="max-h-[55vh] overflow-y-auto" hidden={!!purgePreview}>
            {entries.map((entry) => (
              <div
                className="flex items-center justify-between gap-3 border-b py-3 last:border-0"
                key={entry.id}
              >
                <div className="min-w-0">
                  <p className="break-all font-medium">
                    {entry.name}
                    {entry.version_no
                      ? " · v" + entry.version_no
                      : "（全部版本）"}
                  </p>
                  <p className="text-xs text-muted-foreground">
                    {assetTypeNames[entry.asset_type] ?? "媒体"} ·{" "}
                    {new Date(entry.created_at).toLocaleString()}
                  </p>
                </div>
                {entry.asset_type === "RENDER" && !owner ? (
                  <span className="text-xs">由所有者恢复</span>
                ) : (
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy}
                    onClick={() => void restore(entry)}
                  >
                    <Undo2 />
                    恢复
                  </Button>
                )}
              </div>
            ))}
            {more && (
              <Button
                variant="ghost"
                disabled={busy}
                onClick={() => void read(entries.length)}
              >
                加载更多
              </Button>
            )}
            {busy && <p role="status">处理中…</p>}
            {!entries.length && !busy && !error && !more && (
              <p className="py-6 text-center text-sm text-muted-foreground">
                回收站为空
              </p>
            )}
          </div>
        </DialogContent>
      </Dialog>
    </>
  );
}
