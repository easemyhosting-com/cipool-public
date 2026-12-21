"use client";

import Link from "next/link";
import { useState } from "react";
import { api } from "@/lib/api";
import { platformLabel, TAG_GUIDE } from "@/lib/operations";
import { age } from "@/lib/overview";
import { usePoll } from "@/lib/usePoll";
import { Button } from "./Button";
import { INPUT } from "./Operations";

export function TailscalePeerPicker() {
  const { data, error, loading, refresh } = usePoll(api.state);
  const [selection, setSelection] = useState("");
  const [requesting, setRequesting] = useState(false);
  const [message, setMessage] = useState("");
  // Only peers carrying a configured worker tag can be configured; others are listed read-only on Workers.
  const peers = data?.machines.filter((machine) => machine.kind === "ssh" && machine.in_inventory && machine.tagged && !machine.enabled) ?? [];
  const workerTags = data?.worker_tags ?? [];
  const untagged = data?.machines.filter((machine) => machine.kind === "ssh" && machine.in_inventory && !machine.tagged && !machine.enabled).length ?? 0;
  const peer = peers.find((machine) => machine.name === selection);

  async function discover() {
    if (requesting) return;
    setRequesting(true);
    setMessage("");
    try {
      await api.discover();
      setMessage("Inventory refresh requested. This list updates as the controller reports peers.");
      await refresh();
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Could not request inventory refresh.");
    } finally {
      setRequesting(false);
    }
  }

  return (
    <div className="flex min-w-0 flex-col gap-2.5 pt-3">
      <p className="text-[13px] text-slate">Choose a discovered peer, then set its login and check the connection on Workers.</p>
      <Button className="w-fit" size="sm" disabled={requesting} onClick={() => void discover()}>
        {requesting ? "Requesting…" : "Refresh inventory"}
      </Button>
      <p role="status" className="text-xs text-slate empty:hidden">{message}</p>
      {error ? <p role="alert" className="text-[13px] text-warn">Could not load the current inventory. {error}</p> : null}
      {loading ? <p role="status" className="text-[13px] text-slate">Loading peers…</p> : null}
      {peers.length ? (
        <label className="flex min-w-0 flex-col gap-1">
          <span className="text-[13px] font-medium">Tailscale peer</span>
          <select className={INPUT} value={peer?.name ?? ""} disabled={!!error} onChange={(event) => setSelection(event.target.value)}>
            <option value="">Select a peer</option>
            {peers.map((machine) => (
              <option key={machine.name} value={machine.name}>{machine.name} · {machine.online ? "Online" : "Offline"}</option>
            ))}
          </select>
        </label>
      ) : data && !error ? (
        untagged && workerTags.length ? (
          <p className="text-[13px] text-slate">
            No tagged peers to add. {untagged} {untagged === 1 ? "device lacks" : "devices lack"} a worker tag
            ({workerTags.join(" or ")}). Tag a machine in Tailscale, then refresh the inventory.{" "}
            <a className="font-medium underline underline-offset-2" href={TAG_GUIDE} target="_blank" rel="noreferrer">How to tag a worker</a>
          </p>
        ) : (
          <p className="text-[13px] text-slate">No disabled Tailscale peers in inventory. Check the controller’s Tailscale connection in Integrations.</p>
        )
      ) : null}
      {peer && data && !error ? (
        <div className="flex flex-col gap-2">
          <p className="text-[13px] text-slate">
            {platformLabel(peer)} · {peer.last_seen === null ? "Never seen online" : `Last seen online ${age(data.now - peer.last_seen)} ago`}
          </p>
          <Link className="w-fit text-[13px] font-medium underline underline-offset-2" href={`/workers/#worker-${encodeURIComponent(peer.name)}`}>
            Configure {peer.name}
          </Link>
        </div>
      ) : null}
    </div>
  );
}
