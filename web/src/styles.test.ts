import { readFileSync, readdirSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";

const root = resolve(process.cwd(), "web/src");
const css = readFileSync(join(root, "styles.css"), "utf8").replaceAll(/\/\*[\s\S]*?\*\//g, "");
const sources = readdirSync(root, { recursive: true, encoding: "utf8" })
  .filter((file) => /\.tsx?$/.test(file) && !/\.test\.tsx?$/.test(file))
  .map((file) => readFileSync(join(root, file), "utf8")).join("\n");

describe("the stylesheet's values", () => {
  // An undefined value fails without a word: the rule is dropped and the text
  // or gap falls back to whatever it inherits.
  it("uses no value that nothing defines", () => {
    const defined = new Set([...css.matchAll(/(--[\w-]+)\s*:/g)].map((match) => match[1]));
    for (const [, name] of sources.matchAll(/["'`](--[\w-]+)["'`]/g)) defined.add(name);
    const missing = [...css.matchAll(/var\(\s*(--[\w-]+)\s*\)/g)].map((match) => match[1]).filter((name) => !defined.has(name));
    expect([...new Set(missing)]).toEqual([]);
  });
});
