// Draws every .mmd file here as a light and a dark SVG with Pele (https://pele.run).
// From the repository root:
//   npm install --no-save --no-package-lock pele@1.13.0 && node docs/diagrams/render.mjs
import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import { render } from "pele";

const themes = {
  "": { bg: "#ffffff", fg: "#1f2328", muted: "#59636e", line: "#1f2328", surface: "#dcefe2", "surface-alt": "#f6f8fa", border: "#1f6b3f" },
  ".dark": { bg: "#0d1117", fg: "#f0f6fc", muted: "#9198a1", line: "#c9d1d9", surface: "#143d26", "surface-alt": "#151b23", border: "#3f8f5f" },
};

// Image viewers differ in CSS support, so replace every variable with its value.
function flatten(svg, theme) {
  const own = {};
  const resolve = (text) => {
    for (let previous; previous !== text; ) {
      previous = text;
      text = text.replace(/var\((--[\w-]+)(?:,([^()]*))?\)/g, (match, name, fallback) =>
        theme[name.replace("--pele-", "")] ?? own[name] ?? fallback ?? match);
    }
    return text;
  };
  const root = svg.match(/^<svg[^>]*? style="([^"]*)"/)[1];
  for (const [, name, value] of root.matchAll(/(--[\w-]+):([^;]+)/g)) own[name] = value;
  svg = resolve(svg.replace(root, root.replace(/--[\w-]+:[^;]+;/g, "")));
  if (svg.includes("var(")) throw new Error("unresolved CSS variable");
  return svg.replace(/^<svg[^>]*>/, (tag) => `${tag}<rect width="100%" height="100%" rx="8" fill="${theme.bg}"/>`);
}

const folder = new URL("./", import.meta.url);
for (const file of readdirSync(folder).filter((name) => name.endsWith(".mmd"))) {
  const { svg, width, height } = render(readFileSync(new URL(file, folder), "utf8"), {
    fontFamily: "Helvetica, Arial, sans-serif", responsive: false, autoDirection: false, padding: 16,
  });
  for (const [suffix, theme] of Object.entries(themes)) {
    writeFileSync(new URL(file.replace(".mmd", `${suffix}.svg`), folder), flatten(svg, theme) + "\n");
  }
  console.log(file, `${width}x${height}`);
}
