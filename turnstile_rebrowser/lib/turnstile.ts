/**
 * Author: Amber Bisht <amberbisht.me>
 * Adapted for xAI register.
 *
 * Interactive widget (size=normal) + rebrowser + ghost-cursor click loop from br.ts.
 * Local api.js swap is OFF by default (CF hash rotates; stale patch breaks mint).
 * Set TURNSTILE_LOCAL_API_JS=1 to re-enable.
 */
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

interface TurnstileData {
  domain: string;
  siteKey: string;
  referer?: string;
  proxy?: {
    username?: string;
    password?: string;
  };
}

function fulfillTargets(domain: string): string[] {
  // Chrome may request with/without trailing slash.
  const out = new Set<string>([domain, domain.endsWith("/") ? domain.slice(0, -1) : domain + "/"]);
  try {
    const u = new URL(domain);
    out.add(u.origin);
    out.add(u.origin + "/");
  } catch {}
  return [...out];
}

async function turnstile(
  { domain, proxy, siteKey, referer }: TurnstileData,
  page: any,
) {
  if (!domain) throw new Error("Missing domain parameter");
  if (!siteKey) throw new Error("Missing siteKey parameter");

  const timeout = (global as any).timeOut || 60000;
  let isResolved = false;
  const targets = fulfillTargets(domain);
  const useLocalApi = process.env.TURNSTILE_LOCAL_API_JS === "1";

  const cl = setTimeout(() => {}, timeout + 5000);

  try {
    if (proxy?.username && proxy?.password) {
      await page.authenticate({
        username: proxy.username,
        password: proxy.password,
      });
    }

    const safeKey = String(siteKey).replace(/\\/g, "\\\\").replace(/'/g, "\\'");
    // Interactive checkbox widget (not invisible) so br.ts click loop can hit ~300px box.
    const htmlContent = `<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>Turnstile</title>
<style>
html,body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f5f5f5;font-family:system-ui,sans-serif}
.turnstile{min-width:300px;min-height:65px}
</style>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=onloadTurnstileCallback" defer></script>
<script>
window.onloadTurnstileCallback = function () {
  turnstile.render('.turnstile', {
    sitekey: '${safeKey}',
    size: 'normal',
    callback: function (token) {
      var c = document.createElement('input');
      c.type = 'hidden';
      c.name = 'cf-response';
      c.value = token;
      document.body.appendChild(c);
    }
  });
};
</script>
</head><body><div class="turnstile"></div></body></html>`;

    await page.setRequestInterception(true);
    page.removeAllListeners("request");
    page.on("request", async (request: any) => {
      try {
        const reqUrl = request.url();
        if (
          request.resourceType() === "document" &&
          targets.includes(reqUrl)
        ) {
          await request.respond({
            status: 200,
            contentType: "text/html",
            body: htmlContent,
          });
          return;
        }
        if (reqUrl.includes("challenges.cloudflare.com/reports/v0/post")) {
          await request.abort();
          return;
        }
        if (
          useLocalApi &&
          /challenges\.cloudflare\.com\/turnstile\/v0\/b\/[^/]+\/api\.js/.test(reqUrl)
        ) {
          const localPath = path.join(__dirname, "js", "api.js");
          try {
            const body = fs.readFileSync(localPath);
            await request.respond({
              status: 200,
              contentType: "application/javascript",
              body,
            });
            return;
          } catch (e) {
            console.error("Failed to serve local api.js:", e);
          }
        }
        if (
          reqUrl.includes("challenges.cloudflare.com") ||
          reqUrl.includes("/cdn-cgi/challenge-platform/")
        ) {
          await request.continue();
          return;
        }
        // allow nothing else (matches Amber: abort non-CF)
        await request.abort();
      } catch {
        try {
          await request.continue();
        } catch {}
      }
    });

    if (referer) {
      await page.setExtraHTTPHeaders({ Referer: referer });
    }

    await page.goto(domain, { waitUntil: "domcontentloaded" });

    await page.waitForFunction(
      () => {
        const el = document.querySelector(
          '[name="cf-response"]',
        ) as HTMLInputElement | null;
        const v = (el && (el.value || el.getAttribute("value"))) || "";
        return v.length > 10;
      },
      { timeout },
    );

    const token = await page.evaluate(() => {
      const el = document.querySelector(
        '[name="cf-response"]',
      ) as HTMLInputElement | null;
      return (el && (el.value || el.getAttribute("value"))) || null;
    });

    isResolved = true;
    clearTimeout(cl);

    if (!token || String(token).length < 10) throw new Error("Failed to get token");
    return token;
  } catch (e) {
    clearTimeout(cl);
    throw e;
  }
}

export default turnstile;
