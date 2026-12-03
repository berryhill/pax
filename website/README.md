# Pax Website

Static Vite website for **Pax**, built directly on the canonical design tokens and SVG/PNG assets in [`../design/`](../design/).

## Commands

```bash
cd website
npm install
npm run dev            # local Vite dev server
npm run export-assets  # regenerate PNG icons & og-card.png from design/ SVGs and sync public/
npm run build          # production static build -> website/dist/
npm run preview        # preview production build locally
npm test               # verify design assets, tokens, and production bundle
```

## Deployment

`vite.config.js` uses `base: './'`, so `website/dist/` deploys without path adjustments to:
- GitHub Pages (project path `/pax/` or custom domain)
- Cloudflare Pages (build command: `npm run build`, output directory: `dist`, root directory: `website`)
- Vercel / Netlify (root directory: `website`, output: `dist`)
