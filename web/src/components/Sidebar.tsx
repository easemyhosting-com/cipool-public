"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef } from "react";
import {
  Activity,
  Diamond,
  Flag,
  Lightbulb,
  LayoutGrid,
  ListOrdered,
  Plug,
  Server,
  SlidersHorizontal,
  Users,
  FolderGit2,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { api } from "@/lib/api";
import { usePoll } from "@/lib/usePoll";
import { BrandMark } from "./icons";
import { ThemeControl } from "./ThemeControl";

interface NavItem {
  href: string;
  label: string;
  icon: LucideIcon;
}

export const MAIN_NAV: NavItem[] = [
  { href: "/", label: "Overview", icon: LayoutGrid },
  { href: "/queue/", label: "Queue", icon: ListOrdered },
  { href: "/workers/", label: "Workers", icon: Server },
  { href: "/repositories/", label: "Repositories", icon: FolderGit2 },
  { href: "/accounts/", label: "Accounts", icon: Users },
  { href: "/activity/", label: "Activity", icon: Activity },
  { href: "/recommendations/", label: "Recommendations", icon: Lightbulb },
];

export const SETUP_NAV: NavItem[] = [
  { href: "/get-started/", label: "Get started", icon: Flag },
  { href: "/integrations/", label: "Integrations", icon: Plug },
  { href: "/settings/", label: "Settings", icon: SlidersHorizontal },
];

export function normalize(path: string): string {
  const trimmed = path.replace(/\/+$/, "");
  return trimmed === "" ? "/" : trimmed;
}

function NavLink({ item, active, trailing }: { item: NavItem; active: boolean; trailing?: React.ReactNode }) {
  const Icon = item.icon;
  const ref = useRef<HTMLAnchorElement>(null);
  // On phones the nav scrolls sideways; keep the current screen in view.
  useEffect(() => {
    if (active) ref.current?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }, [active]);
  return (
    <Link
      ref={ref}
      href={item.href}
      aria-current={active ? "page" : undefined}
      className={`flex h-[34px] shrink-0 items-center gap-2.5 rounded-lg px-2.5 text-sm whitespace-nowrap transition-colors ${
        active ? "bg-fog font-semibold text-primary" : "font-medium text-slate hover:bg-fog hover:text-ink"
      }`}
    >
      <Icon className="size-4 shrink-0" strokeWidth={1.8} aria-hidden="true" />
      <span className="flex-1">{item.label}</span>
      {trailing}
    </Link>
  );
}

export function Sidebar() {
  const path = normalize(usePathname() ?? "/");
  const { data, error } = usePoll(api.onboarding, 10000);
  const live = error ? undefined : data?.live;

  return (
    <aside className="flex w-full shrink-0 flex-col gap-3 border-b border-line bg-surface px-3 py-3 md:sticky md:top-0 md:h-screen md:w-58 md:gap-6 md:overflow-y-auto md:border-r md:border-b-0 md:py-5 md:[&>*]:shrink-0">
      <div className="flex items-center justify-between gap-3 md:flex-col md:items-stretch md:gap-6">
      <div className="flex items-center gap-2.5 px-2 py-1">
        <BrandMark className="size-[26px] text-primary" />
        <div className="flex flex-col">
          <span className="text-xl font-extrabold tracking-tight">CIPool</span>
        </div>
      </div>

      <div role="status" className={`flex items-center gap-2 rounded-[10px] border px-2.5 py-2 text-sm font-semibold ${
        live === false ? "border-dry-line bg-dry-wash text-dry" : "border-line bg-fog text-ink"
      }`}>
        {live === false ? <Diamond className="size-4 shrink-0" aria-hidden="true" /> : null}
        {live === undefined ? (error ? "Mode unavailable" : "Checking mode…") : live ? "Live" : "Dry run"}
      </div>
      </div>

      <nav aria-label="Main" className="-mx-1 flex gap-0.5 overflow-x-auto px-1 py-1 md:mx-0 md:flex-col md:px-0">
        {MAIN_NAV.map((item) => (
          <NavLink key={item.href} item={item} active={path === normalize(item.href)} />
        ))}
      </nav>

      <nav aria-label="Setup" className="-mx-1 flex items-center gap-0.5 overflow-x-auto px-1 py-1 md:mx-0 md:flex-col md:items-stretch md:px-0">
        <span className="shrink-0 px-2.5 text-xs font-medium text-slate md:pb-1.5">Setup</span>
        {SETUP_NAV.map((item) => (
          <NavLink
            key={item.href}
            item={item}
            active={path === normalize(item.href)}
            trailing={
              item.href === "/get-started/" && data && data.completed < data.total ? (
                <span className="font-mono text-xs font-semibold text-ok">
                  {data.completed}/{data.total}
                </span>
              ) : null
            }
          />
        ))}
      </nav>

      <ThemeControl />
    </aside>
  );
}
