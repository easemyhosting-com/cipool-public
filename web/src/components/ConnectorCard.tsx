import {
  Bell,
  ChartLine,
  ChevronRight,
  CreditCard,
  Globe,
  Grip,
  Hexagon,
  KeyRound,
  Package,
  Server,
  Waypoints,
} from "lucide-react";
import type { ComponentType, SVGProps } from "react";
import { STATUS } from "@/lib/status";
import type { Connector } from "@/lib/types";
import { GitHubMark } from "./icons";
import { StatusPill } from "./StatusPill";

const ICONS: Record<string, ComponentType<SVGProps<SVGSVGElement>>> = {
  github_app: GitHubMark,
  billing: CreditCard,
  token_fallback: KeyRound,
  ssh_workers: Server,
  tailscale: Grip,
  runner_image: Package,
  ntfy: Bell,
  prometheus: ChartLine,
  otlp: Waypoints,
  fleethub: Globe,
  kubernetes_arc: Hexagon,
};

export function ConnectorIcon({ id, className = "size-5" }: { id: string; className?: string }) {
  const Icon = ICONS[id] ?? Server;
  return <Icon className={className} strokeWidth={1.7} aria-hidden="true" />;
}

export function ConnectorCard({
  connector,
  description,
  selected,
  onSelect,
}: {
  connector: Connector;
  description: string;
  selected: boolean;
  onSelect: () => void;
}) {
  const status = STATUS[connector.status];
  return (
    <button
      type="button"
      onClick={onSelect}
      aria-pressed={selected}
      className={`flex w-full flex-col gap-3.5 rounded-xl bg-surface p-4 text-left transition-shadow ${
        selected
          ? "border-[1.5px] border-green shadow-[0_0_0_3px_var(--color-ok-wash)]"
          : "border border-line hover:shadow-[0_2px_8px_rgba(20,20,19,0.06)]"
      }`}
    >
      <span className="flex items-center justify-between">
        <span className="flex size-9 items-center justify-center rounded-[9px] bg-fog text-ink">
          <ConnectorIcon id={connector.id} />
        </span>
        <StatusPill tone={status.tone}>{status.label}</StatusPill>
      </span>
      <span className="flex flex-1 flex-col gap-1">
        <span className="text-[15px] font-semibold tracking-[-0.01em]">{connector.name}</span>
        <span className="text-[13px] leading-[18px] text-slate">{description}</span>
      </span>
      <span className="flex items-center justify-between border-t border-line pt-3">
        <span className="text-xs font-medium">{connector.summary}</span>
        <ChevronRight className="size-3.5 text-slate" strokeWidth={2} aria-hidden="true" />
      </span>
    </button>
  );
}

export function ConnectorRow({
  connector,
  description,
  selected,
  onSelect,
}: {
  connector: Connector;
  description: string;
  selected: boolean;
  onSelect: () => void;
}) {
  const status = STATUS[connector.status];
  return (
    <button
      type="button"
      onClick={onSelect}
      aria-pressed={selected}
      className={`flex w-full flex-wrap items-center gap-x-3.5 gap-y-1.5 border-t sm:flex-nowrap border-line px-1 py-3.5 text-left ${selected ? "bg-fog" : "hover:bg-fog/60"}`}
    >
      <span className="flex size-7 shrink-0 items-center justify-center rounded-[7px] bg-fog">
        <ConnectorIcon id={connector.id} className="size-4" />
      </span>
      <span className="min-w-0 flex-1 text-sm font-semibold sm:w-[150px] sm:flex-none">{connector.name}</span>
      <span className="order-last w-full pl-[42px] text-[13px] text-slate sm:order-none sm:w-auto sm:flex-1 sm:pl-0">{description}</span>
      <span className="flex shrink-0 justify-end sm:w-28">
        <StatusPill tone={status.tone}>{status.label}</StatusPill>
      </span>
      <ChevronRight className="size-3.5 shrink-0 text-slate" strokeWidth={2} aria-hidden="true" />
    </button>
  );
}
