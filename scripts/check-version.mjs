// 版本对齐校验：package.json / pyproject.toml / src/jav_scribe/__init__.py
// 用法：node scripts/check-version.mjs [期望版本]
//   不带参数 = 仅校验三处互相一致（本地发版前随手跑）
//   带参数   = 额外校验等于该值（CI 里传 tag 版本，refs/tags/client-v0.4.0 → 0.4.0）
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// fileURLToPath：Windows 上 URL .pathname 是 /D:/... 形态，readFileSync 会解析成 D:\D:\...（盘符翻倍）
const root = dirname(fileURLToPath(import.meta.url));
const read = (p) => readFileSync(join(root, "..", p), "utf-8");

const vPkg = JSON.parse(read("package.json")).version;
const vPyproject = (read("pyproject.toml").match(/^version = "([^"]+)"/m) || [])[1];
const vInit = (read("src/jav_scribe/__init__.py").match(/__version__ = "([^"]+)"/) || [])[1];

const sources = [
  ["package.json", vPkg],
  ["pyproject.toml", vPyproject],
  ["src/jav_scribe/__init__.py", vInit],
];

const bad = sources.filter(([, v]) => !v);
if (bad.length) {
  console.error(`[check-version] 解析失败: ${bad.map(([n]) => n).join(", ")}`);
  process.exit(1);
}

const distinct = [...new Set(sources.map(([, v]) => v))];
if (distinct.length > 1) {
  console.error(`[check-version] 版本不一致:\n  ${sources.map(([n, v]) => `${n} = ${v}`).join("\n  ")}`);
  process.exit(1);
}

const expected = process.argv[2];
if (expected && expected !== vPkg) {
  console.error(`[check-version] tag 版本 ${expected} 与 package.json 版本 ${vPkg} 不一致`);
  process.exit(1);
}
console.log(`[check-version] OK: 三处对齐 v${vPkg}`);
