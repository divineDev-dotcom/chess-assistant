import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const dist = resolve(root, 'dist');
const source = await readFile(resolve(dist, 'index.html'), 'utf8');
const baseUrl = 'https://chesssk.site/';
const pages = {
  downloads: {
    title: 'Choose your Chess Assistant.',
    description: 'Choose the Windows Chess Assistant download that fits your play: the complete Stockfish and Maia bundle, Stockfish without Maia, or the app without bundled engines.',
  },
  about: {
    title: 'Chess is for everyone.',
    description: 'Meet Chess Assistant, a free and open source chess companion that brings game review, learning, play, and accessibility together.',
  },
  guide: {
    title: 'Find your next move.',
    description: 'Explore Chess Assistant setup, board controls, keyboard shortcuts, engine and AI settings, study, training, and complete user documentation.',
  },
  changelog: {
    title: 'A better chess companion, one release at a time.',
    description: 'Read the latest Chess Assistant updates and release history directly from the project changelog.',
  },
  contact: {
    title: 'Let’s make chess better together.',
    description: 'Contact the Chess Assistant team about testing, contributing, donations, bug reports, and suggestions.',
  },
};

for (const [path, data] of Object.entries(pages)) {
  const canonical = `${baseUrl}${path}/`;
  const html = source
    .replace(/<title>[^<]*<\/title>/, `<title>${data.title} | Chess Assistant</title>`)
    .replace(/(<meta name="description" content=")[^"]*("\s*\/?>)/, `$1${data.description}$2`)
    .replace(/(<meta property="og:title" content=")[^"]*("\s*\/?>)/, `$1${data.title} | Chess Assistant$2`)
    .replace(/(<meta property="og:description" content=")[^"]*("\s*\/?>)/, `$1${data.description}$2`)
    .replace(/(<link rel="canonical" href=")[^"]*("\s*\/?>)/, `$1${canonical}$2`);
  const output = resolve(dist, path, 'index.html');
  await mkdir(dirname(output), { recursive: true });
  await writeFile(output, html, 'utf8');
}

const sitemap = `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n${['', ...Object.keys(pages).map((path) => `${path}/`)].map((path) => `  <url><loc>${baseUrl}${path}</loc></url>`).join('\n')}\n</urlset>\n`;
await writeFile(resolve(dist, 'sitemap.xml'), sitemap, 'utf8');
await writeFile(resolve(dist, 'robots.txt'), 'User-agent: *\nAllow: /\nSitemap: https://chesssk.site/sitemap.xml\n', 'utf8');
