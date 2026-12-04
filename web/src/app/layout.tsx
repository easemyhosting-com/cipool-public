import type { Metadata } from "next";
import "@fontsource-variable/bricolage-grotesque";
import "@fontsource-variable/red-hat-mono";
import { AppShell } from "@/components/AppShell";
import { restoreThemeScript } from "@/lib/theme";
import "./globals.css";

export const metadata: Metadata = {
  title: "CIPool",
  description: "Shared CI runner pool controller",
  robots: { index: false, follow: false },
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: restoreThemeScript }} />
      </head>
      <body className="font-sans">
        <AppShell>{children}</AppShell>
      </body>
    </html>
  );
}
