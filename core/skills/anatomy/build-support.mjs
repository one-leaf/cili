// Browser-side helper for build.js. The kit is loaded as a real ES module
// here; for the final page its source is inlined so the output is standalone.
import * as k from "./kit/iso-kit.mjs";

const strip = (source) => source.replace(/^export /gm, "");

async function sourceOf(relative) {
  const response = await fetch(new URL(relative, import.meta.url));
  if (!response.ok) throw new Error(`${relative}: HTTP ${response.status}`);
  return strip(await response.text());
}

export function kitScript() {
  return sourceOf("./kit/iso-kit.mjs");
}

export function glScript() {
  return sourceOf("./kit/gl.mjs");
}

// Assemble the standalone page exactly like upstream's pageHtml call sites.
export async function page({ title, theme = "dark", body, live = "", webgl = false, width }) {
  const script = (await kitScript()) + (webgl ? await glScript() : "") + (live || "");
  return k.pageHtml({ title, theme, body, script, width });
}
