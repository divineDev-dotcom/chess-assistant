# Chess Assistant website

React + Vite static site, prepared for GitHub Pages at `https://chesssk.site/`.

## Run locally

```powershell
cd website
npm install
npm run dev
```

To enable contact submissions, copy `.env.example` to `.env.local` and replace the example endpoint with the endpoint from your Formspree form. Never put private API keys in a Vite environment variable.

## Deploy

The `Deploy website to GitHub Pages` workflow builds this directory and deploys it when changes land on `master` or when run manually. In the repository's **Settings → Pages**, set `chesssk.site` as the custom domain and choose **GitHub Actions** as the build and deployment source. The build creates a static entry page for every website section, which keeps direct links working on GitHub Pages.

The download page looks up the newest GitHub release and links directly to its three Windows ZIP assets. The user guide and changelog are fetched as Markdown from the repository's `master` branch and rendered as accessible HTML.

To enable contact submissions on the deployed site, add a repository **Actions variable** named `FORMSPREE_ENDPOINT` with the endpoint from the Formspree form. The workflow passes it to Vite as `VITE_FORMSPREE_ENDPOINT`; without it, the contact form explains that setup is pending and does not accept messages.
