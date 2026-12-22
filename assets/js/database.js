// Register files before importing so a failed batch can be split without
// transferring the same ArrayBuffers to the DuckDB worker twice.
export async function importParquets(conn, names, create = false) {
  const paths = names.map((name) => `'${name.replaceAll("'", "''")}'`).join(", ");
  const select = `
    SELECT t.*, substr(lpad(t.sql, 11, '0'), 1, 6) AS sq, g.distrito, g.subpref, g.lat, g.lon
    FROM read_parquet([${paths}], union_by_name = true) t
    LEFT JOIN geo g ON g.sq = substr(lpad(t.sql, 11, '0'), 1, 6)`;
  if (!create) {
    // Years built by different pipeline versions can differ in columns: add the new ones first
    const have = new Set(
      (await conn.query(`SELECT column_name FROM (DESCRIBE itbi)`)).toArray().map((r) => r.column_name),
    );
    for (const r of (await conn.query(`DESCRIBE ${select}`)).toArray()) {
      if (!have.has(r.column_name))
        await conn.query(`ALTER TABLE itbi ADD COLUMN "${r.column_name}" ${r.column_type}`);
    }
  }
  await conn.query(create ? `CREATE TABLE itbi AS ${select}` : `INSERT INTO itbi BY NAME ${select}`);
}

export async function appendYears(conn, entries, loadedYears, failed) {
  if (!entries.length) return;
  try {
    await importParquets(conn, entries.map((e) => e.file));
    for (const e of entries) loadedYears.add(e.year);
  } catch (error) {
    // INSERT is atomic. Isolate unreadable files while retaining healthy years.
    if (entries.length === 1) {
      console.error(error);
      failed.push(entries[0].year);
      return;
    }
    const middle = Math.floor(entries.length / 2);
    await appendYears(conn, entries.slice(0, middle), loadedYears, failed);
    await appendYears(conn, entries.slice(middle), loadedYears, failed);
  }
}
