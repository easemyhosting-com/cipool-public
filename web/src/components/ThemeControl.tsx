"use client";

import { Monitor, Moon, Sun } from "lucide-react";
import { useEffect, useId, useState } from "react";
import { THEME_STORAGE_KEY, parseTheme } from "@/lib/theme";

type Theme = ReturnType<typeof parseTheme>;

const OPTIONS = [
  { value: "light", label: "Light", icon: Sun },
  { value: "dark", label: "Dark", icon: Moon },
  { value: "system", label: "System", icon: Monitor },
] satisfies { value: Theme; label: string; icon: typeof Sun }[];

export function ThemeControl() {
  const groupName = useId();
  const [theme, setTheme] = useState<Theme>("system");

  useEffect(() => {
    setTheme(parseTheme(document.documentElement.dataset.theme));
  }, []);

  function changeTheme(next: Theme) {
    document.documentElement.dataset.theme = next;
    setTheme(next);
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      // Keep the selected theme for this page if browser storage is blocked.
    }
  }

  return (
    <fieldset className="min-w-0 max-w-56">
      <legend className="mb-1.5 px-2.5 text-xs font-medium text-slate">Theme</legend>
      <div className="grid grid-cols-3 gap-0.5 rounded-[10px] border border-line bg-fog p-0.5">
        {OPTIONS.map(({ value, label, icon: Icon }) => (
          <label key={value} className="relative min-w-0 cursor-pointer">
            <input
              type="radio"
              name={groupName}
              value={value}
              checked={theme === value}
              onChange={() => changeTheme(value)}
              className="peer sr-only"
            />
            <span className="flex min-h-9 items-center justify-center gap-1 rounded-lg border border-transparent text-xs font-semibold text-slate transition-colors hover:text-ink peer-checked:border-line peer-checked:bg-surface peer-checked:text-primary peer-focus-visible:outline-2 peer-focus-visible:outline-offset-[-2px] peer-focus-visible:outline-primary">
              <Icon className="size-3.5 shrink-0" strokeWidth={1.8} aria-hidden="true" />
              {label}
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}
