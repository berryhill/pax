import { defineConfig } from 'vite';

export default defineConfig({
  // Relative base ensures the static build works on GitHub Pages (/pax/),
  // custom domains (/), Cloudflare Pages, Vercel, or local static servers.
  base: './',
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
    sourcemap: false,
  },
});
