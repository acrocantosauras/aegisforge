const { defineConfig } = require("next");

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // Emit a self-contained server bundle for the production Docker image.
  output: "standalone",
  // The app does not use next/image. Disable the built-in image optimizer so the
  // /_next/image endpoint (a recurring Next.js advisory surface) is not exposed.
  images: { unoptimized: true },
  // Legacy routes folded into their canonical replacements. Kept as redirects
  // so old links don't fall through to the dynamic /requests/[id] route.
  async redirects() {
    return [
      { source: "/logs", destination: "/system", permanent: false },
      { source: "/requests/new", destination: "/execute", permanent: false },
    ];
  },
  async rewrites() {
    const apiUrl = process.env.NEXT_PUBLIC_API_URL?.trim();
    // Never silently proxy production traffic to localhost. In production a
    // missing value yields no rewrite rather than a localhost destination;
    // the client surfaces the missing configuration itself.
    if (!apiUrl) {
      if (process.env.NODE_ENV !== "production") {
        return [
          {
            source: "/api/:path*",
            destination: "http://localhost:8000/api/:path*",
          },
        ];
      }
      return [];
    }
    return [
      {
        source: "/api/:path*",
        destination: `${apiUrl}/api/:path*`,
      },
    ];
  },
};

module.exports = nextConfig;
