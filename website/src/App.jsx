import { useEffect, useMemo, useRef, useState } from 'react';
import DOMPurify from 'dompurify';
import { marked } from 'marked';

const OWNER = 'divineDev-dotcom';
const REPO = 'chess-assistant';
const RAW = `https://raw.githubusercontent.com/${OWNER}/${REPO}/master`;
const GITHUB = `https://github.com/${OWNER}/${REPO}`;
const ROUTES = ['home', 'downloads', 'about', 'guide', 'changelog', 'contact'];
const TITLES = {
  home: 'Your game, understood.', downloads: 'Choose your Chess Assistant.',
  about: 'Chess is for everyone.', guide: 'Find your next move.',
  changelog: 'A better chess companion, one release at a time.',
  contact: 'Let’s make chess better together.',
};
const DESCRIPTIONS = {
  home: 'An accessible chess desktop companion for analysis, study, training, and play. Built for keyboard and screen-reader users, and welcoming to every chess player.',
  downloads: 'Choose the Windows Chess Assistant download that fits your play: the complete Stockfish and Maia bundle, Stockfish without Maia, or the app without bundled engines.',
  about: 'Meet Chess Assistant, a free and open source chess companion that brings game review, learning, play, and accessibility together.',
  guide: 'Explore Chess Assistant setup, board controls, keyboard shortcuts, engine and AI settings, study, training, and complete user documentation.',
  changelog: 'Read the latest Chess Assistant updates and release history directly from the project changelog.',
  contact: 'Contact the Chess Assistant team about testing, contributing, donations, bug reports, and suggestions.',
};
const DOCS = [
  ['User manual', 'docs/user_manual.md'],
  ['Keyboard shortcuts', 'docs/keyboard_shortcuts.md'],
  ['Professional workflows', 'docs/professional_workflows.md'],
  ['Chess intelligence', 'docs/on_device_ml.md'],
  ['Installation and setup', 'docs/installation.md'],
  ['Troubleshooting', 'docs/troubleshooting.md'],
];
const VARIANTS = [
  { key: 'full', title: 'The complete setup', included: 'Stockfish + Maia-3', description: 'Everything included for game analysis, local engine play, and move predictions.', recommended: true },
  { key: 'without-maia', title: 'Engine essentials', included: 'Stockfish, no Maia-3', description: 'Full local engine analysis and play, with a smaller download and no Maia prediction model.' },
  { key: 'without-maia-stockfish', title: 'App only', included: 'No Maia-3 or Stockfish', description: 'The complete app for study, game libraries, Lichess, and connected cloud-engine analysis.' },
];

function currentRoute() {
  const base = import.meta.env.BASE_URL;
  const path = window.location.pathname.startsWith(base)
    ? window.location.pathname.slice(base.length)
    : window.location.pathname.replace(/^\/+/, '');
  const route = path.split('/').filter(Boolean)[0] || 'home';
  return ROUTES.includes(route) ? route : 'home';
}

function pageHref(route) {
  const base = import.meta.env.BASE_URL;
  return route === 'home' ? base : `${base}${route}/`;
}

function safeHtml(markdown) {
  const html = marked.parse(markdown, { gfm: true, breaks: false });
  return DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
}

function Markdown({ url, label }) {
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const contentRef = useRef(null);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    fetch(url, { signal: controller.signal, headers: { Accept: 'text/plain' } })
      .then((response) => {
        if (!response.ok) throw new Error(`GitHub returned ${response.status}`);
        return response.text();
      })
      .then(setText)
      .catch((cause) => {
        if (cause.name !== 'AbortError') setError(`Could not load ${label} from GitHub. Check your connection or read it in the repository.`);
      })
      .finally(() => setLoading(false));
    return () => controller.abort();
  }, [url, label]);

  useEffect(() => {
    if (!contentRef.current) return;
    for (const link of contentRef.current.querySelectorAll('a[href]')) {
      const href = link.getAttribute('href') || '';
      if (href.startsWith('#')) continue;
      if (!/^https?:/i.test(href)) {
        link.href = new URL(href, `${GITHUB}/blob/master/docs/`).href;
      }
      if (link.origin !== window.location.origin) {
        link.target = '_blank';
        link.rel = 'noreferrer';
      }
    }
  }, [text]);

  const html = useMemo(() => text ? safeHtml(text) : '', [text]);
  if (loading) return <p className="state" role="status">Loading {label}…</p>;
  if (error) return <div className="state error" role="status">{error}<p><a className="text-link" href={`${GITHUB}/blob/master/${url.replace(`${RAW}/`, '')}`}>Open {label} on GitHub</a></p></div>;
  return <article ref={contentRef} className="markdown" aria-label={label} dangerouslySetInnerHTML={{ __html: html }} />;
}

function App() {
  const [route, setRoute] = useState(currentRoute);
  const [release, setRelease] = useState(null);
  const [releaseError, setReleaseError] = useState(false);
  const [formState, setFormState] = useState('idle');
  const formEndpoint = import.meta.env.VITE_FORMSPREE_ENDPOINT || '';

  useEffect(() => {
    const update = () => setRoute(currentRoute());
    window.addEventListener('popstate', update);
    return () => window.removeEventListener('popstate', update);
  }, []);

  useEffect(() => {
    const label = route === 'home' ? 'Your game, understood.' : TITLES[route];
    document.title = `${label} | Chess Assistant`;
    const description = document.querySelector('meta[name="description"]');
    if (description) description.content = DESCRIPTIONS[route];
    const canonical = document.querySelector('link[rel="canonical"]');
    if (canonical) canonical.href = new URL(pageHref(route), window.location.origin).href;
    window.scrollTo({ top: 0, behavior: 'auto' });
  }, [route]);

  useEffect(() => {
    const controller = new AbortController();
    fetch(`https://api.github.com/repos/${OWNER}/${REPO}/releases/latest`, {
      signal: controller.signal,
      headers: { Accept: 'application/vnd.github+json' },
    }).then((response) => {
      if (!response.ok) throw new Error('Release information is unavailable.');
      return response.json();
    }).then(setRelease).catch((error) => {
      if (error.name !== 'AbortError') setReleaseError(true);
    });
    return () => controller.abort();
  }, []);

  async function submitContact(event) {
    event.preventDefault();
    if (!formEndpoint) { setFormState('setup'); return; }
    const form = event.currentTarget;
    setFormState('sending');
    try {
      const response = await fetch(formEndpoint, {
        method: 'POST', body: new FormData(form),
        headers: { Accept: 'application/json' },
      });
      if (!response.ok) throw new Error('Formspree could not accept this message.');
      form.reset();
      setFormState('sent');
    } catch {
      setFormState('failed');
    }
  }

  const page = useMemo(() => {
    switch (route) {
      case 'downloads': return <Downloads release={release} error={releaseError} />;
      case 'about': return <About />;
      case 'guide': return <Guide />;
      case 'changelog': return <Changelog />;
      case 'contact': return <Contact onSubmit={submitContact} state={formState} configured={Boolean(formEndpoint)} />;
      default: return <Home />;
    }
  }, [route, release, releaseError, formState, formEndpoint]);

  return <>
    <a className="skip-link" href="#main-content">Skip to content</a>
    <header className="site-header">
      <a href={pageHref('home')} className="brand" aria-label="Chess Assistant home">
        <span className="brand-mark" aria-hidden="true">♞</span>
        <span>Chess <b>Assistant</b></span>
      </a>
      <nav className="main-nav" aria-label="Main navigation">
        {ROUTES.slice(1).map((item) => <a key={item} href={pageHref(item)} aria-current={route === item ? 'page' : undefined}>{item === 'guide' ? 'User guide' : item === 'changelog' ? 'Changelog' : item[0].toUpperCase() + item.slice(1)}</a>)}
      </nav>
      <a className="button button-small button-dark header-cta" href={pageHref('downloads')}>Download <span aria-hidden="true">↗</span></a>
    </header>

    <main id="main-content" tabIndex="-1">
      <div className="page-transition" key={route}>{page}</div>
    </main>

    <Footer />
  </>;
}

function PageIntro({ eyebrow, title, text }) {
  return <div className="page-intro"><p className="eyebrow">{eyebrow}</p><h1>{title}</h1><p className="intro-copy">{text}</p></div>;
}

function Home() {
  return <>
    <section className="hero wrap" aria-labelledby="hero-title">
      <div className="hero-copy">
        <p className="eyebrow"><span className="eyebrow-dot" /> CHESS, OPENED UP</p>
        <h1 id="hero-title">Your game,<br /><em>understood.</em></h1>
        <p className="hero-lead">A chess companion that makes every position easier to explore. Review your games, learn at your pace, build your library, and play with confidence.</p>
        <div className="hero-actions"><a className="button button-accent" href={pageHref('downloads')}>Find your version <span aria-hidden="true">→</span></a><a className="button button-light" href={pageHref('guide')}>Explore the guide</a></div>
        <div className="hero-proof"><span aria-hidden="true">⌨</span><span>Designed for keyboard and screen-reader play</span></div>
      </div>
      <div className="hero-art" aria-label="Illustration of an accessible chessboard showing a developing position">
        <div className="art-caption"><span>POSITION EXPLORER</span><span>01 — 08</span></div>
        <ChessArt />
        <div className="analysis-card"><span className="analysis-icon" aria-hidden="true">↗</span><span><b>One move at a time</b><small>Explore. Understand. Improve.</small></span><span className="analysis-score">+0.4</span></div>
        <span className="art-orbit orbit-one" aria-hidden="true"/><span className="art-orbit orbit-two" aria-hidden="true"/>
      </div>
    </section>

    <section className="trust-strip" aria-label="Product highlights"><div className="wrap trust-items"><span>Built for accessibility</span><i aria-hidden="true"/><span>Local-first analysis</span><i aria-hidden="true"/><span>One connected chess workspace</span></div></section>

    <section className="section wrap" aria-labelledby="features-heading">
      <div className="section-heading"><div><p className="eyebrow">A CLEARER WAY TO PLAY</p><h2 id="features-heading">Everything around<br />the board, together.</h2></div><p>From your first lesson to your thousandth game, your tools stay in one accessible place.</p></div>
      <div className="feature-grid">
        <Feature number="01" title="Review with purpose" text="See critical moments, candidate moves, and where your game changed. Add engine analysis when you want more detail." symbol="↗" />
        <Feature number="02" title="Learn by doing" text="Follow guided lessons, solve positions on the board, and keep track of what you have practiced." symbol="♘" />
        <Feature number="03" title="Make your library yours" text="Bring in PGN collections, find players and positions, and build opening lines from the games you study." symbol="▤" />
        <Feature number="04" title="Play your way" text="Use keyboard-first boards, local engines, connected Lichess features, and cloud engine analysis you choose." symbol="♙" />
      </div>
    </section>

    <section className="access-section"><div className="wrap access-layout"><div className="access-mark" aria-hidden="true">⌨</div><div><p className="eyebrow">MADE TO BE PLAYED</p><h2>The whole board.<br /><em>Under your control.</em></h2><p>Navigate squares, hear pieces and moves, and reach useful actions from the keyboard. Chess Assistant is built with screen-reader access at the center, so the board stays part of the game.</p><a className="text-link" href={pageHref('guide')}>See the board shortcuts <span aria-hidden="true">→</span></a></div><div className="access-keys" aria-label="Example board controls"><kbd>←</kbd><kbd>↑</kbd><kbd>↓</kbd><kbd>→</kbd><kbd>Enter</kbd><kbd>Ctrl</kbd><kbd>K</kbd><span>Explore and act without leaving the board</span></div></div></section>

    <section className="cta-section wrap"><p className="eyebrow">YOUR NEXT GAME STARTS HERE</p><h2>Bring your chess life<br />into one place.</h2><p>Free, open source, and ready for your next move.</p><div className="hero-actions"><a className="button button-accent" href={pageHref('downloads')}>Download Chess Assistant <span aria-hidden="true">→</span></a><a className="button button-light" href={pageHref('about')}>Meet the project</a></div></section>
  </>;
}

function ChessArt() {
  const pieces = ['♜','','','♛','','♜','','','♟','♟','','♟','','♟','♟','♟','','','♞','','','♟','','','♙','','♙','','♙','','','♙','','♙','','♙','','','','','','','♘','','','♙','','','♕','','','','','','','♙','♙','♙','♙','','♙','♙','♙','♖','','♗','','♔','♗','♘','♖'];
  return <div className="board-frame"><div className="board-coordinates" aria-hidden="true"><span>8</span><span>7</span><span>6</span><span>5</span><span>4</span><span>3</span><span>2</span><span>1</span></div><div className="chess-art" role="img" aria-label="Decorative chessboard illustration, not an interactive game board">{pieces.map((piece, i) => <div key={i} className={`art-square ${(Math.floor(i / 8) + i % 8) % 2 ? 'dark' : 'light'} ${i === 28 || i === 35 ? 'highlight' : ''}`} aria-hidden="true"><span className={i < 32 ? 'black-piece' : 'white-piece'}>{piece}</span></div>)}</div><div className="file-coordinates" aria-hidden="true">{'abcdefgh'.split('').map((file) => <span key={file}>{file}</span>)}</div></div>;
}

function Feature({ number, title, text, symbol }) {
  return <article className="feature-card"><div className="feature-top"><span>{number}</span><span className="feature-symbol" aria-hidden="true">{symbol}</span></div><h3>{title}</h3><p>{text}</p><span className="feature-line" aria-hidden="true" /></article>;
}

function Downloads({ release, error }) {
  const latest = release?.assets || [];
  const assetFor = (variant) => latest.find((asset) => asset.name.includes(`windows-x64-${variant}.zip`));
  return <div className="wrap page-wrap">
    <PageIntro eyebrow="GET STARTED" title="Choose your Chess Assistant." text="Every version includes the same accessible chess workspace. Pick the engine bundle that fits the way you want to play." />
    <div className="release-banner" role="status"><span className="release-dot" aria-hidden="true"/><span>{release ? <>Latest release: <b>{release.tag_name}</b></> : error ? 'Latest release information is temporarily unavailable.' : 'Checking the latest release…'}</span><a href={`${GITHUB}/releases/latest`}>All releases <span aria-hidden="true">↗</span></a></div>
    <div className="download-grid" aria-label="Choose a Windows installation">
      {VARIANTS.map((variant) => {
        const asset = assetFor(variant.key);
        return <article key={variant.key} className={`download-card ${variant.recommended ? 'recommended' : ''}`}>
          {variant.recommended && <span className="recommended-label">RECOMMENDED</span>}
          <p className="eyebrow">WINDOWS 10 / 11 · 64-BIT</p><h2>{variant.title}</h2><p className="bundle-label">{variant.included}</p><p className="download-description">{variant.description}</p>
          <a className={`button ${variant.recommended ? 'button-accent' : 'button-dark'} download-button`} href={asset?.browser_download_url || `${GITHUB}/releases/latest`} aria-label={`Download ${variant.title} for Windows`}>
            {asset ? 'Download ZIP' : 'View latest release'} <span aria-hidden="true">↓</span>
          </a>
          <p className="download-meta">{asset ? `${formatBytes(asset.size)} · ${release.tag_name}` : 'Release assets appear here after the next successful release build.'}</p>
          <details><summary>What is included?</summary><p>{variant.key === 'full' ? 'The complete app with Stockfish for local analysis and Maia-3 for move predictions.' : variant.key === 'without-maia' ? 'The full app and bundled Stockfish. Maia-3 move predictions are not included.' : 'The app without bundled engines. You can connect a supported cloud engine or configure a local UCI engine later.'} Unzip the entire download and launch ChessAssistant.exe.</p></details>
        </article>;
      })}
    </div>
    <section className="download-help"><div><p className="eyebrow">AFTER YOU DOWNLOAD</p><h2>Three steps to your first board.</h2></div><ol><li><span>01</span><div><b>Unzip the complete folder</b><p>Keep all files together, including the _internal folder.</p></div></li><li><span>02</span><div><b>Open ChessAssistant.exe</b><p>No separate Python installation is needed.</p></div></li><li><span>03</span><div><b>Choose where to begin</b><p>Import a game, start a lesson, or open the command finder with Ctrl+K.</p></div></li></ol></section>
    <p className="download-footnote">The app currently supports 64-bit Windows 10 and 11. Read the <a href={pageHref('guide')}>installation and setup guide</a> for first-run steps and engine settings.</p>
  </div>;
}

function formatBytes(bytes = 0) {
  if (!bytes) return '';
  return `${(bytes / 1024 / 1024).toFixed(0)} MB`;
}

function About() {
  return <div className="wrap page-wrap">
    <PageIntro eyebrow="ABOUT THE PROJECT" title="Chess is for everyone." text="Chess Assistant brings the tools around the game into one welcoming, keyboard-first desktop app." />
    <section className="about-lead"><div className="about-quote-mark" aria-hidden="true">“</div><div><h2>Good chess software should let you think about the position—not fight the interface.</h2><p>That idea guides every board, shortcut, report, and study tool in this project.</p></div></section>
    <div className="about-columns"><article><p className="eyebrow">THE IDEA</p><h3>Tools that work together.</h3><p>Chess Assistant brings game review, an expandable chess library, guided learning, training, opening preparation, and engine play into one desktop workspace. Import games and keep your notes, exercises, and study lines close to the positions that inspired them.</p></article><article><p className="eyebrow">ACCESSIBILITY</p><h3>Access belongs at the board.</h3><p>Keyboard navigation and screen-reader support are part of the experience, not an extra mode. You can explore squares, identify pieces, make moves, and reach analysis with shortcuts designed to keep your attention on the game.</p></article><article><p className="eyebrow">OPEN SOURCE</p><h3>Built in the open.</h3><p>Chess Assistant is free and open source under the GNU General Public License. Players and contributors can explore the code, report issues, suggest changes, and help improve the project.</p></article></div>
    <div className="about-cta"><div><h2>Help shape what comes next.</h2><p>Try the app, share feedback, or join the project on GitHub.</p></div><a className="button button-light" href={`${GITHUB}`} target="_blank" rel="noreferrer">Visit the project <span aria-hidden="true">↗</span></a></div>
    <div className="about-links"><a href={pageHref('downloads')}>Download the app <span aria-hidden="true">→</span></a><a href={pageHref('guide')}>Read the user guide <span aria-hidden="true">→</span></a><a href={pageHref('contact')}>Contact the project <span aria-hidden="true">→</span></a></div>
  </div>;
}

function Guide() {
  const [selected, setSelected] = useState(DOCS[0][1]);
  const selectedDoc = DOCS.find(([, path]) => path === selected) || DOCS[0];
  return <div className="wrap page-wrap guide-page">
    <PageIntro eyebrow="USER GUIDE" title="Find your next move." text="Get comfortable with your board, learn the shortcuts, and find clear steps for every part of Chess Assistant." />
    <section className="guide-start" aria-labelledby="quick-start"><div><p className="eyebrow">A QUICK START</p><h2 id="quick-start">From download<br />to your first game.</h2><p>Install the app, find a workspace, and keep the keyboard close.</p><a className="text-link" href={`${GITHUB}/blob/master/docs/installation.md`} target="_blank" rel="noreferrer">Full setup guide <span aria-hidden="true">↗</span></a></div><ol><li><span>1</span><div><b>Download a version</b><p>Choose the complete bundle, Stockfish without Maia, or the app only.</p></div></li><li><span>2</span><div><b>Open the app</b><p>Extract all files and start ChessAssistant.exe.</p></div></li><li><span>3</span><div><b>Press Ctrl+K</b><p>Search for the action or workspace you need, from the board or main window.</p></div></li><li><span>4</span><div><b>Explore the board</b><p>Use the arrow keys to hear the square and piece. Press Enter on a piece, then on its legal destination.</p></div></li></ol></section>
    <section className="quick-reference" aria-labelledby="shortcut-heading"><div className="section-heading compact"><div><p className="eyebrow">KEEP THESE CLOSE</p><h2 id="shortcut-heading">Start with these keys.</h2></div><p>Every shortcut can be reviewed and configured in Settings.</p></div><div className="shortcut-grid"><KeyCard keys="Arrow keys" label="Explore squares"/><KeyCard keys="Enter" label="Select a piece or destination"/><KeyCard keys="Ctrl + K" label="Open the command palette"/><KeyCard keys="Shift + A / D" label="Previous / next position"/><KeyCard keys="B · C · E" label="Best move · candidates · evaluation"/><KeyCard keys="Escape" label="Close the board and return"/></div><a className="text-link" href="#guide" onClick={(event) => { event.preventDefault(); setSelected('docs/keyboard_shortcuts.md'); document.getElementById('guide-reader')?.scrollIntoView({ behavior: 'smooth' }); }}>Read every shortcut <span aria-hidden="true">↓</span></a></section>
    <section className="settings-overview" aria-labelledby="settings-heading"><p className="eyebrow">MAKE IT YOURS</p><h2 id="settings-heading">One place for your settings.</h2><div className="settings-grid"><div><b>General &amp; access</b><p>Board shortcuts, announcements, and accessible controls.</p></div><div><b>Engine &amp; analysis</b><p>Choose local or connected cloud analysis, engine strength, and candidate lines.</p></div><div><b>Lichess &amp; live</b><p>Account connection, game imports, live feeds, and move announcements.</p></div><div><b>AI coach</b><p>Provider, model, coaching style, and commentary preferences.</p></div><div><b>On-device intelligence</b><p>Maia predictions and player learning options when those components are installed.</p></div><div><b>Storage &amp; library</b><p>Game database location, backups, imports, and library health.</p></div></div><p className="settings-note">Open Settings from the app menu or search for it in Ctrl+K. Select a settings tab and choose <b>Save this tab</b> to apply your changes.</p></section>
    <section id="guide-reader" className="guide-reader" aria-labelledby="manual-reader-heading"><div className="reader-heading"><div><p className="eyebrow">COMPLETE USER DOCUMENTATION</p><h2 id="manual-reader-heading">Explore the guide.</h2></div><a className="text-link" href={`${GITHUB}/tree/master/docs`} target="_blank" rel="noreferrer">All documentation <span aria-hidden="true">↗</span></a></div><div className="reader-layout"><nav className="doc-nav" aria-label="Documentation pages">{DOCS.map(([title, path]) => <button key={path} type="button" className={selected === path ? 'selected' : ''} aria-current={selected === path ? 'page' : undefined} onClick={() => setSelected(path)}>{title}<span aria-hidden="true">→</span></button>)}</nav><div className="doc-content" aria-live="polite"><Markdown key={selected} url={`${RAW}/${selected}`} label={selectedDoc[0]} /></div></div></section>
  </div>;
}

function KeyCard({ keys, label }) {
  return <div className="key-card"><kbd>{keys}</kbd><span>{label}</span></div>;
}

function Changelog() {
  return <div className="wrap page-wrap"><PageIntro eyebrow="WHAT'S NEW" title="A better chess companion, one release at a time." text="See what has changed in Chess Assistant. This page reads the project's changelog directly from GitHub." /><div className="changelog-layout"><aside className="changelog-aside"><div className="release-stamp"><span aria-hidden="true">✳</span><b>Made in the open.</b><p>Every improvement is shared with the people who use it.</p></div><a className="text-link" href={`${GITHUB}/commits/master/CHANGELOG.md`} target="_blank" rel="noreferrer">View history on GitHub <span aria-hidden="true">↗</span></a></aside><div className="changelog-content"><Markdown url={`${RAW}/CHANGELOG.md`} label="Chess Assistant changelog" /></div></div></div>;
}

function Contact({ onSubmit, state, configured }) {
  return <div className="wrap page-wrap contact-page"><PageIntro eyebrow="CONTACT & COMMUNITY" title="Let’s make chess better together." text="Tell us what’s working, what you’d like to see, or where you could use a hand." /><div className="contact-layout"><aside className="contact-aside"><p className="eyebrow">A NOTE FROM YOU GOES A LONG WAY</p><h2>Every perspective makes the board better.</h2><p>Share your testing experience, help improve the project, ask about supporting development, or tell us about a problem.</p><div className="contact-aside-link"><span className="contact-icon" aria-hidden="true">⌘</span><div><b>Open source, together</b><a href={GITHUB} target="_blank" rel="noreferrer">Explore Chess Assistant on GitHub ↗</a></div></div><div className="contact-aside-link"><span className="contact-icon" aria-hidden="true">♧</span><div><b>Prefer an issue?</b><a href={`${GITHUB}/issues/new/choose`} target="_blank" rel="noreferrer">Report it on GitHub ↗</a></div></div></aside><section className="form-panel" aria-labelledby="contact-form-title"><h2 id="contact-form-title">Send a message</h2><p className="form-intro">Fields marked <span aria-hidden="true">*</span> are required.</p><form onSubmit={onSubmit}>
    <div className="form-row"><div className="field"><label htmlFor="full-name">Full name <span aria-hidden="true">*</span></label><input id="full-name" name="name" autoComplete="name" required maxLength="120" /></div><div className="field"><label htmlFor="email">Email address <span aria-hidden="true">*</span></label><input id="email" name="email" type="email" autoComplete="email" required maxLength="254" /></div></div>
    <div className="field"><label htmlFor="contact-type">What is your message about? <span aria-hidden="true">*</span></label><select id="contact-type" name="contact_type" required defaultValue=""><option value="" disabled>Choose a topic</option><option value="testing">Testing the app</option><option value="contribution">Open source contribution</option><option value="donations">Donations and support</option><option value="bug">Bug report</option><option value="suggestion">Suggestion</option></select></div>
    <div className="field"><label htmlFor="message">Your message <span aria-hidden="true">*</span></label><textarea id="message" name="message" rows="6" required maxLength="5000" /></div>
    <input className="honeypot" type="text" name="website" tabIndex="-1" autoComplete="off" aria-hidden="true" />
    <button className="button button-dark submit-button" type="submit" disabled={state === 'sending' || !configured}>{state === 'sending' ? 'Sending…' : 'Send your message'} <span aria-hidden="true">→</span></button>
    <div className="form-status" role="status" aria-live="polite">{state === 'sent' && 'Thanks for reaching out. Your message has been sent.'}{state === 'failed' && 'Your message could not be sent. Please try again or open an issue on GitHub.'}{state === 'setup' && 'The contact form needs its Formspree endpoint configured.'}{!configured && state === 'idle' && 'The form is ready; submissions will be enabled when the project Formspree endpoint is added.'}</div>
    </form></section></div></div>;
}

function Footer() {
  return <footer className="site-footer"><div className="wrap footer-main"><div className="footer-brand"><a href={pageHref('home')} className="brand"><span className="brand-mark" aria-hidden="true">♞</span><span>Chess <b>Assistant</b></span></a><p>A little more room to think.<br />Chess, opened up for everyone.</p></div><div className="footer-links"><div><b>Explore</b><a href={pageHref('downloads')}>Downloads</a><a href={pageHref('guide')}>User guide</a><a href={pageHref('changelog')}>Changelog</a></div><div><b>Project</b><a href={pageHref('about')}>About</a><a href={pageHref('contact')}>Contact</a><a href={GITHUB} target="_blank" rel="noreferrer">GitHub ↗</a></div></div></div><div className="wrap footer-bottom"><span>© {new Date().getFullYear()} Chess Assistant contributors</span><span>Free and open source · GPL-3.0-or-later</span><a href={`${GITHUB}/blob/master/LICENSE`} target="_blank" rel="noreferrer">License ↗</a></div></footer>;
}

export default App;
