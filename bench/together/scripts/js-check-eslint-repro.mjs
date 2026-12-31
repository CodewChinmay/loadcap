import fs from "node:fs";
import { ESLint } from "eslint";

fs.rmSync(".eslintcache", { force: true });
fs.writeFileSync("a.js", "export const a = 1;\n");

// Stands in for somebody who saves a.js while ESLint is running.
const saveDuringLint = { create: () => ({ "Program:exit"() { fs.writeFileSync("a.js", "undefinedName();\n"); } }) };

const lint = async (cache, save) => {
	const eslint = new ESLint({
		cache,
		cacheStrategy: process.argv[2] ?? "metadata",
		overrideConfigFile: true,
		overrideConfig: [{
			plugins: { demo: { rules: { save: { create: (c) => (globalThis.save ? saveDuringLint.create(c) : {}) } } } },
			rules: { "no-undef": "error", "demo/save": "error" },
		}],
	});
	globalThis.save = save;
	const [result] = await eslint.lintFiles(["a.js"]);
	return result.errorCount;
};

console.log("1. with cache, file is saved during the run:", await lint(true, true), "errors");
console.log("2. with cache, nothing changes any more:   ", await lint(true, false), "errors");
console.log("3. without cache:                          ", await lint(false, false), "errors");
