// Browser baseline recorded against f21194a and the 2026-12-05 edition.
const assert = require("node:assert/strict");
const cases = [
  ["", 456301, 430000, 4286, 34629],
  ["rua=PAULISTA&num=1000", 0, 0, 0, 0],
  ["rua=SANTOS", 3867, 440000, 4302, 216],
  ["dist=PINHEIROS", 9415, 769200, 7263, 1058],
  ["cep=01310", 453, 312400, 7619, 17],
  ["raio=500&centro=-23.56,-46.65", 1845, 400000, 5278, 84],
  ["ipca=1", 456301, 477495, 4729, 34629],
  ["fator=0.56", 456301, 430000, 7653, 34629],
  ["atip=0", 490930, 445000, 4296, 0],
  ["ano=2019", 67263, 350000, 3478, 3494],
];

async function regression(page, url) {
  page.setDefaultTimeout(120000);
  await page.goto(url);
  await page.waitForSelector("#kpis .value");
  await page.waitForFunction(() => document.querySelector("#basis").textContent.includes("34.629"));
  for (const [params, ...expected] of cases) {
    if (params)
      await page.evaluate((params) => {
        history.pushState(null, "", "?" + params);
        dispatchEvent(new PopStateEvent("popstate"));
      }, params);
    if (params === "ano=2019")
      await page.waitForFunction(() => document.querySelector("#kpis .value").textContent === "67.263");
    await page.waitForSelector("#status.ok");
    const actual = await page.evaluate(() => {
      const values = Array.from(
        document.querySelectorAll("#kpis .value"),
        (el) => +el.textContent.replace(/\D/g, ""),
      );
      return [
        values[0],
        values[2],
        values[4],
        +document
          .querySelector("#basis")
          .textContent.match(/([\d.]+) fora/)[1]
          .replaceAll(".", ""),
      ];
    });
    console.log(params || "city", actual);
    assert.deepEqual(actual, expected, params);
  }
}
module.exports = regression;
if (require.main === module)
  (async () => {
    const browser = await require("playwright").chromium.launch();
    try {
      await regression(await browser.newPage(), process.argv[2] || "http://127.0.0.1:8080/");
    } finally {
      await browser.close();
    }
  })().catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
