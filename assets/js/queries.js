export async function materialize(conn, q, src, wBase, atipOn, table, ATIP_MIN_N, ATIP_K) {
  await conn.query(`
    CREATE OR REPLACE TABLE ${table} AS
    SELECT s.*, ${src === "v_real" ? "1.0" : "coalesce(i._f, 1)"} AS _adj
    FROM ${src} s
    LEFT JOIN (SELECT ym AS _ym, f AS _f FROM ipca) i ON i._ym = strftime(s.data_transacao, '%Y-%m')
    WHERE ${wBase}`);

  let nAtip = 0;
  if (atipOn) {
    const [before] = await q(`SELECT count(*) AS n FROM ${table}`);
    await conn.query(`
    CREATE OR REPLACE TABLE ref_atip AS
    SELECT segmento, sq,
           median(valor_transacao * _adj / area_m2) FILTER (WHERE area_m2 > 0) AS med_m2,
           median(valor_transacao * _adj) AS med_v
    FROM ${table}
    GROUP BY 1, 2
    HAVING count(*) >= ${ATIP_MIN_N}`);
    await conn.query(`
    DELETE FROM ${table} USING ref_atip r
    WHERE r.segmento IS NOT DISTINCT FROM ${table}.segmento AND r.sq = ${table}.sq
      AND (CASE WHEN ${table}.area_m2 > 0 AND r.med_m2 > 0 THEN ${table}.valor_transacao * ${table}._adj / ${table}.area_m2 / r.med_m2
                ELSE ${table}.valor_transacao * ${table}._adj / r.med_v END) NOT BETWEEN 1.0 / ${ATIP_K} AND ${ATIP_K}`);
    const [after] = await q(`SELECT count(*) AS n FROM ${table}`);
    nAtip = before.n - after.n;
  }
  return nAtip;
}
