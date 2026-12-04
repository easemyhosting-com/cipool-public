// Copy the static export into the Python package so `cipool serve` can serve it.
import { copyFileSync, cpSync, existsSync, mkdirSync, rmSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const web = dirname(dirname(fileURLToPath(import.meta.url)));
const source = join(web, "out");
const target = join(web, "..", "cipool", "web_dist");
if (!existsSync(join(source, "index.html"))) {
  console.error("next build did not produce out/index.html");
  process.exit(1);
}
rmSync(target, { recursive: true, force: true });
cpSync(source, target, { recursive: true });
// Keep the notices for bundled dashboard code and the distributed fonts with the static files.
const notices = join(target, "third-party-licenses");
mkdirSync(notices);
for (const [packageName, licenseFile, noticeFile] of [
  ["next", "license.md", "next.txt"],
  ["react", "LICENSE", "react.txt"],
  ["react-dom", "LICENSE", "react-dom.txt"],
  ["lucide-react", "LICENSE", "lucide-react.txt"],
  ["zod", "LICENSE", "zod.txt"],
  ["@fontsource-variable/bricolage-grotesque", "LICENSE", "bricolage-grotesque.txt"],
  ["@fontsource-variable/red-hat-mono", "LICENSE", "red-hat-mono.txt"],
]) {
  copyFileSync(join(web, "node_modules", packageName, licenseFile), join(notices, noticeFile));
}
console.log(`Copied dashboard build to ${target}`);
