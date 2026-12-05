const HOST_NAME = "org.nvda.chess_assistant";
const MAX_PAGE_TEXT = 150_000;
const status = document.getElementById("status");
const sendButton = document.getElementById("send");

function lichessReference(url) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "https:" || !["lichess.org", "www.lichess.org"].includes(parsed.hostname)) {
      return null;
    }
    const analysis = parsed.pathname.match(/^\/analysis\/standard\/([A-Za-z0-9]{8})\/?$/);
    if (analysis) {
      return { url: `https://lichess.org/analysis/standard/${analysis[1]}`, kind: "analysis" };
    }
    const study = parsed.pathname.match(/^\/study\/([A-Za-z0-9]{8})(?:\/([A-Za-z0-9]{8}))?\/?$/);
    if (study) {
      const chapter = study[2] ? `/${study[2]}` : "";
      return { url: `https://lichess.org/study/${study[1]}${chapter}`, kind: study[2] ? "study_chapter" : "study" };
    }
    return null;
  } catch {
    return null;
  }
}

function cleanPageUrl(value) {
  const parsed = new URL(value);
  if (!["https:", "http:"].includes(parsed.protocol) || !parsed.hostname || parsed.username || parsed.password) {
    throw new Error("Only ordinary HTTP or HTTPS pages can be sent.");
  }
  parsed.search = "";
  parsed.hash = "";
  return parsed.href;
}

sendButton.addEventListener("click", async () => {
  sendButton.disabled = true;
  status.textContent = "Reading the selected page…";
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.id || !tab.url) throw new Error("No active browser page is available.");
    const [page] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: (textLimit) => ({
        url: location.href,
        title: document.title,
        text: (document.body?.innerText || "").slice(0, textLimit),
        fen: (() => {
          const board = document.querySelector("cg-board");
          if (!board) return null;
          const exposedFen = board.dataset.fen || board.closest(".cg-wrap")?.dataset.fen ||
            document.querySelector("[data-fen]")?.dataset.fen;
          if (typeof exposedFen === "string" && /^(?:[pnbrqkPNBRQK1-8]+\/){7}[pnbrqkPNBRQK1-8]+ [wb] /.test(exposedFen)) {
            return exposedFen;
          }
          const pieces = new Map();
          for (const piece of board.querySelectorAll(":scope > piece")) {
            const match = (piece.className || "").match(/\b(white|black)\s+(pawn|knight|bishop|rook|queen|king)\b.*\bsquare-([a-h][1-8])\b/);
            if (match) pieces.set(match[3], (match[1] === "white" ? "PNBRQK" : "pnbrqk")["pawn knight bishop rook queen king".split(" ").indexOf(match[2])]);
          }
          if (!pieces.size) return null;
          let placement = "";
          for (let rank = 8; rank >= 1; rank--) {
            let empty = 0;
            for (let file = 0; file < 8; file++) {
              const square = `${"abcdefgh"[file]}${rank}`;
              const piece = pieces.get(square);
              if (piece) {
                if (empty) placement += empty;
                empty = 0;
                placement += piece;
              } else empty++;
            }
            if (empty) placement += empty;
            if (rank > 1) placement += "/";
          }
          const activePly = board.dataset.ply || board.closest(".cg-wrap")?.dataset.ply ||
            document.querySelector(".analyse__moves [data-ply].active, .analyse__moves [data-ply][aria-current='true']")?.dataset.ply;
          const turn = board.dataset.turn || board.getAttribute("data-turn") ||
            ([...board.classList].find(value => /^turn-(white|black)$/.test(value)) || "").slice(5) ||
            ((document.body?.innerText || "").match(/\b(white|black) to move\b/i) || [])[1]?.toLowerCase() ||
            (activePly !== undefined && Number.isFinite(Number(activePly))
              ? (Number(activePly) % 2 ? "black" : "white") : null);
          if (turn !== "white" && turn !== "black") return null;
          const fullmove = Math.max(1, Number(activePly || 0) / 2 + 1);
          return `${placement} ${turn === "white" ? "w" : "b"} - - 0 ${Math.floor(fullmove)}`;
        })(),
      }),
      args: [MAX_PAGE_TEXT],
    });
    const observed = page?.result;
    if (!observed || typeof observed.url !== "string") throw new Error("The selected page did not expose readable content.");
    const title = typeof observed.title === "string" ? observed.title.slice(0, 240) : "Selected browser page";
    const reference = lichessReference(observed.url);
    let request;
    if (reference) {
      request = {
        protocol: 1,
        action: "queue_chess_reference",
        url: reference.url,
        kind: reference.kind,
        title,
      };
    } else {
      let text = typeof observed.text === "string" ? observed.text.slice(0, MAX_PAGE_TEXT) : "";
      if (typeof observed.fen === "string") text += `\nCurrent board FEN: ${observed.fen}`;
      if (!text.trim()) throw new Error("No readable page text was found.");
      request = {
        protocol: 1,
        action: "queue_chess_reference",
        url: cleanPageUrl(observed.url),
        kind: "page_content",
        title,
        content: text,
      };
    }
    const response = await chrome.runtime.sendNativeMessage(HOST_NAME, request);
    status.textContent = response?.message || (response?.ok ? "Page sent." : "The native host returned no status.");
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Could not send the selected chess page.";
  } finally {
    sendButton.disabled = false;
  }
});
