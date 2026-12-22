WITH predios AS (
 SELECT a.id, count(b.valor) FILTER (b.area BETWEEN a.area*.75 AND a.area*1.25) n,
 median(b.valor) FILTER (b.area BETWEEN a.area*.75 AND a.area*1.25) pred,
 count(b.valor) total, median(b.valor) geral
 FROM alvos a LEFT JOIN historico b ON a.predio=b.predio AND a.q=b.q AND a.unidade IS DISTINCT FROM b.unidade
 GROUP BY a.id
), entorno AS (
 SELECT a.id, count(*) FILTER (d2<=90000) n300, median(b.valor) FILTER (d2<=90000) m300,
 count(*) n700, median(b.valor) m700,
 count(*) FILTER (d2<=90000 AND b.predio<>a.predio) fora300,
 median(b.valor) FILTER (d2<=90000 AND b.predio<>a.predio) v300,
 count(*) FILTER (b.predio<>a.predio) fora700,
 median(b.valor) FILTER (b.predio<>a.predio) v700
 FROM alvos a JOIN viz ON a.q=origem
 JOIN historico b ON destino=b.q AND b.area BETWEEN a.area*.75 AND a.area*1.25 AND a.unidade IS DISTINCT FROM b.unidade
 GROUP BY a.id
), fontes AS (
 SELECT a.*, p.* EXCLUDE(id), e.* EXCLUDE(id),
 CASE WHEN n>=5 THEN pred WHEN total>=5 THEN geral WHEN n300>=5 THEN m300 WHEN n700>=5 THEN m700 END atual,
 CASE WHEN fora300>=5 THEN v300 WHEN fora700>=5 THEN v700 END externo,
 CASE WHEN n>0 AND externo IS NOT NULL THEN 'mistura' WHEN n>=5 THEN 'predio_area'
 WHEN total>=5 THEN 'predio' WHEN n300>=5 OR n700>=5 THEN 'raio' ELSE 'insuficiente' END nivel,
 CASE WHEN nivel='mistura' THEN n/(n+0.25) END peso,
 CASE WHEN nivel='mistura' THEN if(fora300>=5,300,700) WHEN nivel='raio' THEN if(n300>=5,300,700) END raio
 FROM alvos a JOIN predios p USING(id) LEFT JOIN entorno e USING(id)
)
SELECT *, coalesce(peso*pred+(1-peso)*externo,atual) estimativa FROM fontes
