"use client";

import { Play } from "lucide-react";
import {
  MediaTrash,
  RemoveMedia,
} from "@/features/assets/components/media-trash";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import {
  EmptyState,
  LoadingState,
  Notice,
  PagePanel,
} from "@/components/ui-kit";
import { productionDeliveryPath } from "@/lib/routes";
import {
  bytes,
  date,
  duration,
  renderLabel,
} from "@/features/rendering/components/render-format";
import { useProject } from "../project-context";
import useProductionList from "../hooks/use-production-list";
import type { ProductionDelivery } from "../production-types";

export default function ProductionDeliveries() {
  const { project, owner, writable } = useProject();
  const rows = useProductionList<ProductionDelivery>({
    projectId: project.id,
    resource: "deliveries",
  });
  return (
    <PagePanel title="成片版本">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border bg-muted/30 px-4 py-3">
        <p className="text-sm text-muted-foreground">共 {rows.total} 个版本</p>
        <div className="flex flex-wrap items-center gap-2">
          {writable && (
            <MediaTrash
              projectId={project.id}
              owner={owner}
              onChanged={rows.refresh}
            />
          )}
          <Button
            variant="outline"
            size="sm"
            disabled={rows.loading}
            onClick={rows.refresh}
          >
            刷新成片版本
          </Button>
        </div>
      </div>
      {project.archived && <Notice>项目已归档，成片历史仍可查阅。</Notice>}
      {rows.error && <Notice tone="error">{rows.error}</Notice>}
      {rows.loading && <LoadingState>正在读取成片版本…</LoadingState>}
      {!rows.loading && !rows.error && rows.items.length === 0 && (
        <EmptyState>
          <h3>暂无成片版本</h3>
        </EmptyState>
      )}
      <div className="flex min-w-0 flex-col gap-3" aria-label="项目成片列表">
        {rows.items.map((row) => {
          const href = productionDeliveryPath(row);
          return (
            <article
              key={row.id}
              className="flex min-w-0 flex-wrap items-start justify-between gap-4 rounded-2xl border bg-background/85 p-5 transition-colors hover:border-input hover:bg-card"
            >
              <div className="flex min-w-0 flex-1 flex-col gap-2">
                <h3 className="break-words text-base">
                  第 {row.episode_no} 集 · {row.episode_title}
                </h3>
                <p className="text-sm">
                  成片 v{row.version_no} · {duration(row.duration_ms)} ·{" "}
                  {bytes(row.byte_size)}
                </p>
                <div className="flex flex-wrap gap-2">
                  <Badge variant={row.is_delivery ? "default" : "secondary"}>
                    {row.is_delivery
                      ? renderLabel(row.acceptance.phase)
                      : row.profile === "PREVIEW"
                        ? "预览版"
                        : "渲染产物 · " + renderLabel(row.acceptance.phase)}
                  </Badge>
                  {row.stale && <Badge variant="outline">素材已失效</Badge>}
                </div>
                <p className="text-xs text-muted-foreground">
                  创建于 {date(row.created_at)}
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {href && (
                  <Button variant="outline" asChild>
                    <Link href={href}>
                      <Play />
                      查看成片
                    </Link>
                  </Button>
                )}
                {owner && writable && (
                  <RemoveMedia
                    projectId={project.id}
                    id={row.asset_version_id}
                    name={
                      "第 " + row.episode_no + " 集 · 成片 v" + row.version_no
                    }
                    onChanged={rows.refresh}
                  />
                )}
              </div>
            </article>
          );
        })}
      </div>
      {rows.total > rows.limit && (
        <nav
          aria-label="成片版本分页"
          className="flex flex-wrap items-center justify-between gap-3"
        >
          <Button
            variant="outline"
            disabled={rows.loading || rows.offset === 0}
            onClick={() => rows.setOffset(rows.offset - rows.limit)}
          >
            上一页成片
          </Button>
          <span className="text-sm text-muted-foreground">
            第 {Math.floor(rows.offset / rows.limit) + 1} 页 · 每页 {rows.limit}{" "}
            项
          </span>
          <Button
            variant="outline"
            disabled={rows.loading || rows.offset + rows.limit >= rows.total}
            onClick={() => rows.setOffset(rows.offset + rows.limit)}
          >
            下一页成片
          </Button>
        </nav>
      )}
    </PagePanel>
  );
}
