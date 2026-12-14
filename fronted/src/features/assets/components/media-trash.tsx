"use client";

import { useRef, useState } from "react";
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

export function MediaTrash({
  projectId,
  onChanged,
  owner,
}: Props & { owner: boolean }) {
  const [open, setOpen] = useState(false);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [busy, setBusy] = useState(false);
  const [more, setMore] = useState(false);
  const [error, setError] = useState("");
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
  return (
    <>
      <Button
        variant="ghost"
        size="sm"
        disabled={busy}
        onClick={() => {
          setEntries([]);
          setMore(false);
          setOpen(true);
          void read();
        }}
      >
        <Trash2 aria-hidden />
        回收站
      </Button>
      <Dialog
        open={open}
        onOpenChange={(value) => {
          if (!busy) setOpen(value);
        }}
      >
        <DialogContent>
          <DialogTitle>项目回收站</DialogTitle>
          <DialogDescription>
            恢复后会重新显示在原来的列表和画布中。
          </DialogDescription>
          {error && <Notice tone="error">{error}</Notice>}
          <div className="max-h-[55vh] overflow-y-auto">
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
                      : "（整个目录）"}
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
