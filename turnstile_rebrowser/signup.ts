/**
 * Full xAI signup via rebrowser Chrome — handles Turnstile natively.
 * Uses the same browser launch as the Turnstile solver (lib/br.ts connect).
 */
import { connect } from "./lib/br";
import { createCursor } from "ghost-cursor";

const TEMPMAIL_API = "https://api.portal-tools.my.id";

// ─── OTP polling ─────────────────────────────────────────────────

async function pollOtp(email: string, timeoutMs: number): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  const seen = new Set<string>();

  while (Date.now() < deadline) {
    try {
      const resp = await fetch(`${TEMPMAIL_API}/api/inbox/${email}`);
      const data = await resp.json() as { messages: Array<{ id: string; subject: string }> };

      for (const msg of data.messages || []) {
        if (seen.has(msg.id)) continue;
        seen.add(msg.id);

        const match = msg.subject.match(/confirmation code:\s*([A-Z0-9]{3})-?([A-Z0-9]{3})/i);
        if (match) return match[1] + match[2];

        const fallback = msg.subject.match(/\b([A-Z0-9]{6})\b/);
        if (fallback && !/^\d{6}$/.test(fallback[1])) return fallback[1];
      }
    } catch {}

    await Bun.sleep(3000);
  }

  throw new Error("OTP not received within timeout");
}

// ─── CLI ─────────────────────────────────────────────────────────

function arg(name: string, def = ""): string {
  const i = process.argv.indexOf(`--${name}`);
  if (i >= 0 && process.argv[i + 1]) return process.argv[i + 1];
  return def;
}

const email = arg("email");
const password = arg("password", "Pass1Dd23??");
const firstName = arg("first", "Alex");
const lastName = arg("last", "Smith");
const timeoutMs = Number(arg("timeout", "120000"));
const chromePath = arg("chrome") || process.env.UC_CHROME_PATH || process.env.CHROME_PATH || "/usr/bin/google-chrome-stable";

if (!email) {
  console.error("usage: bun signup.ts --email user@domain.com [--password P] [--first F] [--last L] [--timeout MS]");
  process.exit(2);
}

(global as any).timeOut = timeoutMs;

let browser: any = null;

try {
  // ── Launch browser (same as solve.ts) ──
  console.error("[0] Launching rebrowser Chrome...");
  const conn = await connect({
    headless: false,
    turnstile: true,
    connectOption: { defaultViewport: { width: 1920, height: 1080 } },
    disableXvfb: false,
    customConfig: { chromePath } as any,
  });
  browser = conn.browser;
  const page = conn.page;
  const cursor = createCursor(page);

  // ── Step 1: Load signup page ──
  console.error("[1] Loading signup page...");
  await page.goto("https://accounts.x.ai/sign-up", { waitUntil: "load", timeout: 60000 });
  await Bun.sleep(2000);

  // Dismiss cookies
  try {
    const acceptBtn = await page.$('button');
    const buttons = await page.$$('button');
    for (const btn of buttons) {
      const text = await btn.evaluate((el: Element) => el.textContent);
      if (text?.includes("Accept All")) {
        await btn.click();
        break;
      }
    }
  } catch {}
  await Bun.sleep(500);

  // ── Step 2: Click "Sign up with email" ──
  console.error("[2] Clicking 'Sign up with email'...");
  const buttons = await page.$$('button');
  for (const btn of buttons) {
    const text = await btn.evaluate((el: Element) => el.textContent);
    if (text?.includes("Sign up with email")) {
      await cursor.click(btn);
      break;
    }
  }
  await Bun.sleep(2000);

  // ── Step 3: Fill email and submit ──
  console.error(`[3] Filling email: ${email}`);
  const emailInput = await page.$('input[type="email"]');
  if (emailInput) await emailInput.type(email, { delay: 30 });
  await Bun.sleep(500);

  const submitBtns = await page.$$('button');
  for (const btn of submitBtns) {
    const text = await btn.evaluate((el: Element) => el.textContent?.trim());
    if (text === "Sign up") {
      await cursor.click(btn);
      break;
    }
  }
  console.error("[3] Email submitted, waiting for OTP screen...");
  await Bun.sleep(4000);

  // ── Step 4: Poll for OTP ──
  console.error("[4] Polling for OTP...");
  const otp = await pollOtp(email, timeoutMs);
  console.error(`[4] OTP received: ${otp}`);

  // ── Step 5: Enter OTP ──
  console.error(`[5] Entering OTP: ${otp}`);
  const otpField = await page.$('input[name="code"]');
  if (otpField) {
    await otpField.click();
    await otpField.type(otp, { delay: 50 });
  }
  await Bun.sleep(1000);

  // Click "Confirm email"
  const confirmBtns = await page.$$('button');
  for (const btn of confirmBtns) {
    const text = await btn.evaluate((el: Element) => el.textContent);
    if (text?.includes("Confirm email")) {
      await cursor.click(btn);
      console.error("[5] OTP confirmed");
      break;
    }
  }
  await Bun.sleep(5000);

  // ── Step 6: Fill password + names ──
  const passField = await page.$('input[type="password"]');
  if (!passField) {
    console.error(JSON.stringify({ success: false, email, error: "Password form not visible" }));
    process.exit(1);
  }

  console.error("[6] Filling password + names...");
  await passField.type(password, { delay: 30 });
  await Bun.sleep(500);

  // Fill name fields
  const allInputs = await page.$$('input');
  for (const inp of allInputs) {
    const visible = await inp.isIntersectingViewport().catch(() => false);
    if (!visible) continue;
    const name = (await inp.evaluate(el => el.getAttribute("name"))) || "";
    if (/given|first/i.test(name)) {
      await inp.type(firstName, { delay: 30 });
      console.error(`[6] First name: ${firstName}`);
    } else if (/family|last/i.test(name)) {
      await inp.type(lastName, { delay: 30 });
      console.error(`[6] Last name: ${lastName}`);
    }
  }
  await Bun.sleep(1000);

  // ── Step 7: Click Turnstile checkbox ──
  console.error("[7] Clicking Turnstile checkbox...");
  const frames = page.frames();
  let turnstileClicked = false;

  for (const frame of frames) {
    if (!frame.url().includes("challenges.cloudflare.com")) continue;
    console.error(`[7] Found Turnstile frame: ${frame.url().slice(0, 80)}`);

    try {
      const body = await frame.$("body");
      if (body) {
        const bodyBox = await body.boundingBox();
        if (bodyBox) {
          await cursor.click({ x: bodyBox.x + 30, y: bodyBox.y + bodyBox.height / 2 });
          console.error("[7] Clicked Turnstile via ghost-cursor");
          turnstileClicked = true;
          break;
        }
      }
    } catch (e) {
      console.error(`[7] Frame error: ${e}`);
    }
  }

  if (!turnstileClicked) {
    const iframes = await page.$$('iframe');
    for (const iframe of iframes) {
      const src = await iframe.evaluate(el => el.getAttribute("src") || "");
      if (src.includes("challenges.cloudflare.com")) {
        const box = await iframe.boundingBox();
        if (box) {
          await cursor.click({ x: box.x + 30, y: box.y + box.height / 2 });
          console.error("[7] Clicked iframe element");
          turnstileClicked = true;
          break;
        }
      }
    }
  }

  // Wait for Turnstile verification
  console.error("[7] Waiting for Turnstile verification...");
  let turnstileVerified = false;
  for (let i = 0; i < 20; i++) {
    const response = await page.evaluate(() => {
      const inp = document.querySelector('[name="cf-turnstile-response"]') as HTMLInputElement;
      return inp?.value || "";
    });
    if (response && response.length > 10) {
      console.error(`[7] Turnstile verified! len=${response.length}`);
      turnstileVerified = true;
      break;
    }
    await Bun.sleep(2000);
  }

  if (!turnstileVerified) {
    console.error("[7] Turnstile NOT verified, trying anyway...");
  }

  // Wait for password validation to complete (spinner disappears)
  console.error("[7] Waiting for password validation...");
  for (let i = 0; i < 20; i++) {
    const hasSpinner = await page.evaluate(() => {
      // Check for loading spinner near password field
      const spinners = document.querySelectorAll('[class*="spinner"], [class*="loading"], [class*="animate-spin"], svg.animate-spin');
      return spinners.length > 0;
    });
    if (!hasSpinner) {
      console.error("[7] Password validation complete (no spinner)");
      break;
    }
    console.error(`[7] Still validating password... (attempt ${i + 1})`);
    await Bun.sleep(1000);
  }
  await Bun.sleep(1000);

  // ── Step 8: Click "Complete sign up" ──
  let capturedAction = "";
  let capturedBody = "";
  page.on("request", (req: any) => {
    const url = req.url();
    if (req.method() === "POST" && url.includes("sign-up") && !url.includes("grpc") && !url.includes("cdn-cgi") && !url.includes("mp/track") && !url.includes("observability")) {
      capturedAction = req.headers()["next-action"] || "";
      capturedBody = (req.postData() || "").slice(0, 500);
      console.error(`[8] CAPTURED POST — next-action: ${capturedAction}`);
      console.error(`[8] body: ${capturedBody.slice(0, 200)}`);
    }
    // Also capture gRPC calls during submit
    if (req.method() === "POST" && url.includes("grpc")) {
      console.error(`[8] gRPC call: ${url.split("/").pop()}`);
    }
  });

  // Check button state before clicking
  const btnState = await page.evaluate(() => {
    const btns = document.querySelectorAll('button');
    for (const btn of btns) {
      if (btn.textContent?.includes("Complete sign up")) {
        return {
          disabled: btn.disabled,
          ariaDisabled: btn.getAttribute("aria-disabled"),
          opacity: getComputedStyle(btn).opacity,
          text: btn.textContent.trim(),
        };
      }
    }
    return null;
  });
  console.error(`[8] Button state: ${JSON.stringify(btnState)}`);

  console.error("[8] Clicking 'Complete sign up'...");
  try {
    const completeBtns = await page.$$('button');
    for (const btn of completeBtns) {
      const text = await btn.evaluate((el: Element) => el.textContent);
      if (text?.includes("Complete sign up")) {
        // Try scroll into view first
        await btn.evaluate(el => el.scrollIntoView({ block: "center" }));
        await Bun.sleep(500);
        await cursor.click(btn);
        console.error("[8] Clicked via ghost-cursor");
        break;
      }
    }
  } catch (e) {
    console.error(`[8] ghost-cursor failed: ${e}`);
  }

  await Bun.sleep(8000);

  // Check if POST was captured
  if (!capturedAction && !capturedBody) {
    console.error("[8] No POST captured after click");
    
    // Check ALL requests made during this time
    console.error("[8] Trying Enter key...");
    await page.keyboard.press("Enter");
    await Bun.sleep(5000);
  }

  console.error(`[8] Captured action: ${capturedAction || 'NONE'}`);
  console.error(`[8] Captured body: ${capturedBody ? capturedBody.slice(0, 200) : 'NONE'}`);

  await Bun.sleep(5000);

  // ── Check result ──
  const url = page.url();
  console.error(`[result] URL: ${url}`);

  const cookies = await browser.cookies();
  const cookieMap: Record<string, string> = {};
  for (const c of cookies) cookieMap[c.name] = c.value;

  const sso = cookieMap["sso"] || cookieMap["sso-rw"] || "";
  const loggedIn = cookieMap["last-logged-in-with"] === "EMAIL";

  if (sso || loggedIn || url.includes("activity") || url.includes("settings")) {
    console.error("[result] SUCCESS!");
    console.log(JSON.stringify({ success: true, email, cookies: cookieMap, sso, url, nextAction: capturedAction }));
    process.exit(0);
  }

  const content = await page.content();
  if (/account created|welcome/i.test(content)) {
    console.error("[result] Account created!");
    console.log(JSON.stringify({ success: true, email, cookies: cookieMap, sso, url, nextAction: capturedAction }));
    process.exit(0);
  }

  await page.screenshot({ path: "/tmp/xai_signup_final.png" });
  console.log(JSON.stringify({ success: false, email, error: `unclear — URL: ${url}`, url, nextAction: capturedAction }));
  process.exit(1);

} catch (e) {
  console.log(JSON.stringify({ success: false, email, error: String(e) }));
  process.exit(1);
} finally {
  try { await browser?.close(); } catch {}
}
