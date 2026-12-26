"use client";

import { useState } from "react";
import { Activity, SendHorizontal } from "lucide-react";
import { FormLabel, Notice } from "@/components/ui-kit";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { Run } from "@/types/api";
import { roles, useAgentStream } from "../hooks/use-agent-stream";

export default function AgentLivePanel({
  run,
  writable,
}: {
  run: Run;
  writable: boolean;
}) {
  const { activity, connection, sending, feedback, sendSteer } =
    useAgentStream(run);
  const [text, setText] = useState("");
  const { agent, delegates, tools, usage, deltas, acknowledgements } = activity;
  return (
    <section
      aria-label="实时剧组活动"
      className="flex min-w-0 flex-col gap-3 rounded-lg border bg-muted/30 p-3 text-sm"
    >
      <div className="flex flex-wrap items-center gap-2">
        <Activity className="size-4" aria-hidden />
        <h4 className="font-medium">实时剧组活动</h4>
        {agent && <Badge variant="secondary">{roles[agent]}</Badge>}
        <span className="ml-auto text-xs text-muted-foreground" role="status">
          {connection}
        </span>
      </div>
      {delegates.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label="委派任务">
          {delegates.map((item) => (
            <li key={item.id}>
              <Badge variant="outline">
                {roles[item.agent]} · {item.state}
              </Badge>
            </li>
          ))}
        </ul>
      )}
      {tools.length ? (
        <ol className="space-y-1.5 text-xs" aria-label="近期工具调用">
          {tools.map((tool) => (
            <li key={tool.id} className="flex items-baseline gap-2">
              <span className="shrink-0 text-muted-foreground">
                {roles[tool.agent]}
              </span>
              <code className="min-w-0 flex-1 break-all">{tool.name}</code>
              <span
                className={
                  tool.status === "失败"
                    ? "shrink-0 text-destructive"
                    : "shrink-0"
                }
              >
                {tool.status}
              </span>
            </li>
          ))}
        </ol>
      ) : (
        <p className="text-xs text-muted-foreground">
          {run.status === "QUEUED"
            ? "排队中，启动后将显示剧组活动。"
            : "正在等待工具调用。"}
        </p>
      )}
      <div
        className="flex flex-wrap gap-x-3 gap-y-1 border-t pt-2 text-xs tabular-nums text-muted-foreground"
        aria-label="连接期间的 Token 用量"
      >
        <span>增量 {deltas}</span>
        <span>输入 {usage.input}</span>
        <span>输出 {usage.output}</span>
        <span>缓存命中 {usage.cacheRead}</span>
        <span>缓存写入 {usage.cacheWrite}</span>
      </div>
      {writable && (
        <form
          className="flex flex-col gap-2"
          onSubmit={async (event) => {
            event.preventDefault();
            if (await sendSteer(text)) setText("");
          }}
        >
          <FormLabel>
            插话指导（Steer）
            <Textarea
              rows={2}
              className="min-h-14 resize-y bg-background"
              placeholder="补充创作方向，例如保留雨声，减少旁白"
              value={text}
              disabled={sending}
              onChange={(event) => setText(event.target.value)}
            />
          </FormLabel>
          <div className="flex flex-wrap items-center justify-end gap-2">
            <span role="status" className="mr-auto text-xs text-success">
              {feedback.queued && !text && "指导已排队"}
            </span>
            <Button type="submit" size="sm" disabled={sending || !text.trim()}>
              <SendHorizontal aria-hidden />
              {sending ? "发送中…" : "发送指导"}
            </Button>
          </div>
          {feedback.error && <Notice tone="error">{feedback.error}</Notice>}
        </form>
      )}
      {acknowledgements.length > 0 && (
        <ul aria-label="近期指导回执" className="text-xs text-muted-foreground">
          {acknowledgements.map((item) => (
            <li key={item.id}>{roles[item.agent]}已收到指导</li>
          ))}
        </ul>
      )}
    </section>
  );
}
