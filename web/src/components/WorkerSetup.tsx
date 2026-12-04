"use client";

import { useState } from "react";
import { AddWorkerForm } from "./AddWorkerForm";
import { TailscalePeerPicker } from "./TailscalePeerPicker";

export function WorkerSetup({ onDone }: { onDone: () => void }) {
  const [opened, setOpened] = useState(false);

  return (
    <div className="flex flex-col gap-4">
      <details className="rounded-lg border border-line p-3" onToggle={(event) => {
        if (event.currentTarget.open) setOpened(true);
      }}>
        <summary className="w-fit cursor-pointer rounded-md text-[13px] font-semibold">Choose a Tailscale peer</summary>
        {opened ? <TailscalePeerPicker /> : null}
      </details>
      <AddWorkerForm onDone={onDone} />
    </div>
  );
}
