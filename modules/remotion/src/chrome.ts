import fs from "node:fs";

const STANDARD_CHROME_PATHS = [
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
  "/usr/bin/chromium-browser",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/Applications/Chromium.app/Contents/MacOS/Chromium",
];

export function detectChromeExecutable(envPath?: string): string | null {
  const override = envPath || process.env.REMOTION_CHROME_EXECUTABLE || process.env.CHROME_PATH;
  if (override && fs.existsSync(override)) {
    return override;
  }
  for (const candidate of STANDARD_CHROME_PATHS) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return null;
}

export function resolveHardwareAccel(hwAccel: boolean): "if-possible" | "disable" {
  return hwAccel ? "if-possible" : "disable";
}
