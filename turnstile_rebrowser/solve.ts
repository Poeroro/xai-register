/**
 * CLI Turnstile mint via rebrowser-puppeteer + interactive widget click.
 * Adapted from Amber-bisht/Cloudflare-Turnstile-Bypass.
 *
 * Usage:
 *   bun solve.ts --sitekey KEY --url https://accounts.x.ai/sign-up
 *   bun solve.ts --sitekey KEY --url https://accounts.x.ai/sign-in --json
 *
 * stdout (default): raw token
 * --json: {"token":"...","elapsed_ms":N,"method":"rebrowser"}
 */
import { connect } from "./lib/br";
import turnstile from "./lib/turnstile";

function arg(name: string, def = ""): string {
  const i = process.argv.indexOf(`--${name}`);
  if (i >= 0 && process.argv[i + 1]) return process.argv[i + 1];
  return def;
}

function hasFlag(name: string): boolean {
  return process.argv.includes(`--${name}`);
}

async function main() {
  const sitekey = arg("sitekey") || process.env.TURNSTILE_SITEKEY || "";
  const url = arg("url") || process.env.TURNSTILE_URL || "";
  const timeoutMs = Number(arg("timeout") || process.env.TURNSTILE_TIMEOUT_MS || "70000");
  const asJson = hasFlag("json");
  const chromePath =
    arg("chrome") ||
    process.env.UC_CHROME_PATH ||
    process.env.CHROME_PATH ||
    "/usr/bin/google-chrome-stable";

  if (!sitekey || !url) {
    console.error("usage: bun solve.ts --sitekey KEY --url URL [--timeout MS] [--json]");
    process.exit(2);
  }

  (global as any).timeOut = timeoutMs;

  const t0 = Date.now();
  let browser: any = null;
  let page: any = null;
  try {
    const conn = await connect({
      headless: false,
      turnstile: true, // enables interactive widget click loop (ghost-cursor + ~300px div)
      connectOption: { defaultViewport: null },
      disableXvfb: false,
      customConfig: { chromePath } as any,
    });
    browser = conn.browser;
    page = conn.page;

    const token = await turnstile({ domain: url, siteKey: sitekey }, page);
    const elapsed_ms = Date.now() - t0;
    if (!token || String(token).length < 10) {
      throw new Error("empty token");
    }
    if (asJson) {
      process.stdout.write(
        JSON.stringify({
          token,
          elapsed_ms,
          method: "rebrowser",
          sitekey,
          url,
        }) + "\n",
      );
    } else {
      process.stdout.write(String(token) + "\n");
    }
  } catch (e: any) {
    const elapsed_ms = Date.now() - t0;
    const msg = e?.message || String(e);
    if (asJson) {
      process.stdout.write(
        JSON.stringify({ error: msg, elapsed_ms, method: "rebrowser" }) + "\n",
      );
    } else {
      console.error(`[turnstile-rebrowser] fail: ${msg} (${elapsed_ms}ms)`);
    }
    process.exit(1);
  } finally {
    try {
      if (page) await page.close();
    } catch {}
    try {
      if (browser) await browser.close();
    } catch {}
  }
}

main();
