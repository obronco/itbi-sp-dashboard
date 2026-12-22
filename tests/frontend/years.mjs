import assert from "node:assert/strict";
import { appendYears } from "../../assets/js/database.js";

const entries = [2025, 2024, 2023].map((year) => ({ year, file: year + ".parquet" }));
for (const corrupt of [false, true]) {
  const inserted = [];
  const conn = {
    async query(sql) {
      if (sql.startsWith("INSERT")) {
        assert.match(sql, /union_by_name = true/);
        if (corrupt && sql.includes("2024.parquet")) throw new Error("Invalid parquet");
        inserted.push(sql);
      }
      return { toArray: () => [] };
    },
  };
  const loaded = new Set([2026]);
  const failed = [];
  const log = console.error;
  try {
    console.error = (error) => assert.equal(error.message, "Invalid parquet");
    await appendYears(conn, entries, loaded, failed);
  } finally {
    console.error = log;
  }
  assert.deepEqual(failed, corrupt ? [2024] : []);
  assert.deepEqual([...loaded], corrupt ? [2026, 2025, 2023] : [2026, 2025, 2024, 2023]);
  assert.equal(inserted.length, corrupt ? 2 : 1);
  for (const { year, file } of entries)
    assert.equal(inserted.filter((sql) => sql.includes(file)).length, Number(loaded.has(year)));
}
