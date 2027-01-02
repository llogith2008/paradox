import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const shotsDir = path.join(__dirname, "screenshots");
fs.mkdirSync(shotsDir, { recursive: true });

const THEMES = ["graphite", "midnight", "emerald", "amber", "crimson", "slate", "frost"];
const DECK_VIEWPORTS = [
  { width: 1280, height: 720 },
  { width: 980, height: 680 },
  { width: 720, height: 520 },
];

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
};

function startServer() {
  return new Promise((resolve) => {
    const srv = http.createServer((req, res) => {
      const urlPath = (req.url || "/").split("?")[0];
      const file = urlPath === "/" ? "index.html" : urlPath.slice(1);
      const full = path.join(__dirname, file);
      if (!full.startsWith(__dirname) || !fs.existsSync(full)) {
        res.writeHead(404);
        res.end("not found");
        return;
      }
      res.writeHead(200, { "Content-Type": MIME[path.extname(full)] || "application/octet-stream" });
      fs.createReadStream(full).pipe(res);
    });
    srv.listen(0, "127.0.0.1", () => resolve(srv));
  });
}

import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

async function loadChromium() {
  for (const name of ["playwright", "playwright-core"]) {
    try {
      return (await import(name)).chromium;
    } catch {
      if (process.env.NODE_PATH) {
        const candidate = path.join(process.env.NODE_PATH, name, "index.mjs");
        const cjs = path.join(process.env.NODE_PATH, name, "index.js");
        if (fs.existsSync(candidate)) return (await import(pathToFileURL(candidate).href)).chromium;
        if (fs.existsSync(cjs)) {
          const req = createRequire(import.meta.url);
          return req(cjs).chromium;
        }
      }
    }
  }
  throw new Error("Playwright not found (install playwright or playwright-core in NODE_PATH)");
}

function findSystemChrome() {
  const candidates = [
    "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
  ];
  return candidates.find((p) => fs.existsSync(p));
}

async function run() {
  const chromium = await loadChromium();
  const executablePath = findSystemChrome();
  const srv = await startServer();
  const port = srv.address().port;
  const baseUrl = `http://127.0.0.1:${port}/`;
  const browser = await chromium.launch({
    headless: true,
    ...(executablePath ? { executablePath } : {}),
  });
  const errors = [];

  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 720 } });
    await page.goto(baseUrl, { waitUntil: "networkidle" });

    // Check Deck across 3 viewports & all 7 themes.
    for (const vp of DECK_VIEWPORTS) {
      await page.setViewportSize(vp);
      for (const theme of THEMES) {
        await page.evaluate((t) => {
          window.__PARADOX_PREVIEW__.setMode("deck");
          window.__PARADOX_PREVIEW__.setTab("chat");
          window.__PARADOX_PREVIEW__.setTheme(t);
        }, theme);

        const res = await page.evaluate(() => {
          const out = { overflow: false, chatLeak: null, overlaps: [], contrastFails: [] };
          if (document.documentElement.scrollWidth > document.documentElement.clientWidth + 1) {
            out.overflow = true;
          }
          const chatText = document.getElementById("chatFeed")?.innerText || "";
          for (const bad of ["(fast=", "expert=", "STEP ", "RPC ", "DELTA "]) {
            if (chatText.includes(bad)) out.chatLeak = bad;
          }

          // Check sibling header/composer/sidebar-card buttons for overlap or clipping.
          const groups = [document.querySelector(".topbar"), document.querySelector(".composer"), document.querySelector(".card-compact")];
          for (const g of groups) {
            if (!g) continue;
            const gr = g.getBoundingClientRect();
            const btns = Array.from(g.querySelectorAll("button, input"));
            for (let i = 0; i < btns.length; i++) {
              const a = btns[i].getBoundingClientRect();
              if (a.right > gr.right + 2 || a.left < gr.left - 2) {
                out.overlaps.push(`clip:${btns[i].textContent?.trim() || btns[i].tagName}`);
              }
              for (let j = i + 1; j < btns.length; j++) {
                const b = btns[j].getBoundingClientRect();
                const ix = Math.min(a.right, b.right) - Math.max(a.left, b.left);
                const iy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
                if (ix > 2 && iy > 2) {
                  out.overlaps.push(`overlap:${i}-${j}`);
                }
              }
            }
          }

          // WCAG relative luminance contrast check on body text, bubble, and primary button.
          const parseRgb = (s) => {
            const m = s.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
            return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : [0, 0, 0];
          };
          const lum = ([r, g, b]) => {
            const f = (c) => {
              const x = c / 255;
              return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4;
            };
            return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
          };
          const ratio = (c1, c2) => {
            const l1 = lum(c1);
            const l2 = lum(c2);
            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
          };
          const checks = [
            ["body", document.body, document.body],
            ["bubble-ai", document.querySelector(".bubble-ai"), document.querySelector(".bubble-ai")],
            ["btn-primary", document.querySelector(".btn-primary"), document.querySelector(".btn-primary")],
          ];
          for (const [name, fgEl, bgEl] of checks) {
            if (!fgEl || !bgEl) continue;
            const cr = ratio(parseRgb(getComputedStyle(fgEl).color), parseRgb(getComputedStyle(bgEl).backgroundColor));
            if (cr < 4.5) out.contrastFails.push(`${name}:${cr.toFixed(2)}`);
          }
          return out;
        });

        if (res.overflow) errors.push(`Deck ${vp.width}x${vp.height} ${theme}: horizontal overflow`);
        if (res.chatLeak) errors.push(`Deck ${vp.width}x${vp.height} ${theme}: diag leak '${res.chatLeak}'`);
        if (res.overlaps.length) errors.push(`Deck ${vp.width}x${vp.height} ${theme}: ${res.overlaps.join(",")}`);
        if (res.contrastFails.length) errors.push(`Deck ${vp.width}x${vp.height} ${theme}: contrast ${res.contrastFails.join(",")}`);

        if (vp.width === 1280 && (theme === "graphite" || theme === "frost")) {
          await page.screenshot({ path: path.join(shotsDir, `deck-${theme}-1280x720.png`) });
        }
        if (vp.width === 720 && theme === "graphite") {
          await page.screenshot({ path: path.join(shotsDir, `deck-graphite-720x520.png`) });
        }
      }
    }

    // Check Floating Orb at 380x300 across Graphite & Frost.
    await page.setViewportSize({ width: 380, height: 300 });
    for (const theme of ["graphite", "frost"]) {
      await page.evaluate((t) => {
        window.__PARADOX_PREVIEW__.setMode("orb");
        window.__PARADOX_PREVIEW__.setTheme(t);
      }, theme);
      const res = await page.evaluate(() => {
        const orbText = document.getElementById("orbChatFeed")?.innerText || "";
        const leaks = ["(fast=", "expert=", "STEP ", "RPC ", "DELTA "].filter((b) => orbText.includes(b));
        const shell = document.getElementById("orbShell").getBoundingClientRect();
        const clips = Array.from(document.querySelectorAll("#orbShell button, #orbShell input"))
          .filter((el) => el.getBoundingClientRect().right > shell.right + 2)
          .map((el) => el.textContent?.trim() || el.tagName);
        return { overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1, leaks, clips };
      });
      if (res.overflow) errors.push(`Orb 380x300 ${theme}: horizontal overflow`);
      if (res.leaks.length) errors.push(`Orb 380x300 ${theme}: leaks ${res.leaks.join(",")}`);
      if (res.clips.length) errors.push(`Orb 380x300 ${theme}: clipped ${res.clips.join(",")}`);
      await page.screenshot({ path: path.join(shotsDir, `orb-${theme}-380x300.png`) });
    }
  } finally {
    await browser.close();
    srv.close();
  }

  if (errors.length) {
    console.error("UI_AUDIT_FAIL:\n" + errors.map((e) => "  - " + e).join("\n"));
    process.exit(1);
  }
  console.log(`UI_AUDIT_OK: ${DECK_VIEWPORTS.length}x${THEMES.length} deck states + 2 orb states verified`);
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
