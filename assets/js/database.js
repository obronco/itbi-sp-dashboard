export async function addParquet(db, conn, buf, name, create) {
  await db.registerFileBuffer(name, new Uint8Array(buf));
  const select = `
    SELECT t.*, substr(lpad(t.sql, 11, '0'), 1, 6) AS sq, g.distrito, g.subpref, g.lat, g.lon
    FROM read_parquet('${name}') t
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
