export function PageHeader({
  title,
  description,
  actions,
}: {
  title: string;
  description: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <header className="flex flex-wrap items-end justify-between gap-6">
      <div className="flex max-w-[560px] flex-col gap-1.5">
        <h1 className="text-2xl leading-tight font-extrabold tracking-[-0.025em]">{title}</h1>
        <p className="text-[15px] leading-6 text-slate">{description}</p>
      </div>
      {actions ? <div className="flex w-full flex-wrap gap-2 sm:w-auto">{actions}</div> : null}
    </header>
  );
}

export function Banner({ tone, children }: { tone: "error" | "info"; children: React.ReactNode }) {
  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      className={`rounded-[10px] px-3.5 py-3 text-[13px] leading-[18px] ${
        tone === "error" ? "bg-err-wash text-err" : "bg-fog text-ink"
      }`}
    >
      {children}
    </div>
  );
}
