import type { NextConfig } from "next";

// Static export served by the Python controller at the site root.
// No Node process runs in production.
const nextConfig: NextConfig = {
  output: "export",
  trailingSlash: true,
  reactStrictMode: true,
  poweredByHeader: false,
  images: { unoptimized: true },
};

export default nextConfig;
