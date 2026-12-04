import type { ComponentPropsWithRef } from "react";

type Variant = "primary" | "secondary";

const VARIANTS: Record<Variant, string> = {
  primary: "bg-primary text-on-brand hover:bg-primary-hover disabled:bg-fog disabled:text-slate",
  secondary: "border border-line bg-surface text-ink hover:bg-fog disabled:text-slate",
};

export function Button({
  variant = "secondary",
  size = "md",
  className = "",
  ...props
}: ComponentPropsWithRef<"button"> & { variant?: Variant; size?: "sm" | "md" }) {
  const sizing = size === "sm" ? "h-[30px] px-3 text-[13px]" : "h-9 px-3.5 text-sm";
  return (
    <button
      type="button"
      {...props}
      className={`inline-flex shrink-0 items-center justify-center gap-2 rounded-[10px] font-semibold transition-colors disabled:cursor-not-allowed ${sizing} ${VARIANTS[variant]} ${className}`}
    />
  );
}
