import { Circle, TriangleAlert, X } from "lucide-react";
import type { Tone } from "@/lib/status";

const TONES = {
  ok: { pill: "bg-ok-wash text-ok", Icon: Circle, fill: "fill-current" },
  warn: { pill: "bg-warn-wash text-warn", Icon: TriangleAlert, fill: "" },
  neutral: { pill: "bg-fog text-slate", Icon: Circle, fill: "" },
  planned: { pill: "bg-fog text-slate", Icon: Circle, fill: "" },
} satisfies Record<Tone, { pill: string; Icon: typeof Circle; fill: string }>;

export function StatusPill({ tone, children }: { tone: Tone | "error"; children: React.ReactNode }) {
  const { pill, Icon, fill } = tone === "error" ? { pill: "bg-err-wash text-err", Icon: X, fill: "" } : TONES[tone];
  return (
    <span className={`inline-flex min-h-[22px] max-w-full items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-semibold ${pill}`}>
      <Icon className={`size-3 shrink-0 ${fill}`} aria-hidden="true" />
      {children}
    </span>
  );
}
