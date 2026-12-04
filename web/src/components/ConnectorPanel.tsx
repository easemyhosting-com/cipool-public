import { X } from "lucide-react";
import { CONNECTOR_HELP } from "@/lib/connectors";
import { STATUS } from "@/lib/status";
import type { Connector } from "@/lib/types";
import { ConnectorIcon } from "./ConnectorCard";
import { StatusPill } from "./StatusPill";

export function ConnectorPanel({ connector, onClose }: { connector: Connector; onClose: () => void }) {
  const help = CONNECTOR_HELP[connector.id];
  const status = STATUS[connector.status];
  return (
    <aside aria-label={`${connector.name} details`} className="flex w-full shrink-0 flex-col gap-6 border-t border-line bg-surface px-4 py-7 sm:px-6 lg:w-[380px] lg:border-t-0 lg:border-l">
      <div className="flex items-start gap-3">
        <span className="flex size-10 shrink-0 items-center justify-center rounded-[10px] bg-fog">
          <ConnectorIcon id={connector.id} className="size-[22px]" />
        </span>
        <div className="flex flex-1 flex-col gap-1.5">
          <h2 className="text-lg font-semibold tracking-[-0.015em]">{connector.name}</h2>
          <span><StatusPill tone={status.tone}>{status.label}</StatusPill></span>
        </div>
        <button type="button" onClick={onClose} aria-label="Close details" className="rounded-md p-1 text-slate hover:text-ink">
          <X className="size-[18px]" strokeWidth={1.8} />
        </button>
      </div>
      <p className="text-sm font-medium">{connector.summary}</p>
      {help ? (
        <>
          <section className="flex flex-col gap-1.5">
            <h3 className="text-[13px] font-semibold">What it does</h3>
            <p className="text-[13px] leading-5 text-slate">{help.what}</p>
          </section>
          <section className="flex flex-col gap-1.5">
            <h3 className="text-[13px] font-semibold">How to set it up</h3>
            <p className="text-[13px] leading-5 text-slate">{help.how}</p>
            {connector.id === "tailscale" ? (
              <a href="/workers/" className="mt-1 w-fit text-[13px] font-semibold text-green underline underline-offset-2">
                Open Workers to connect Tailscale
              </a>
            ) : null}
          </section>
          {help.cli ? (
            <div className="rounded-[10px] bg-fog p-3 font-mono text-xs leading-[18px]">{help.cli}</div>
          ) : null}
        </>
      ) : null}
    </aside>
  );
}
