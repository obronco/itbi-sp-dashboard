WITH entrada AS (
 SELECT $1::VARCHAR unidade, strip_accents(upper($2::VARCHAR)) rua, $3::BIGINT numero,
 $4::DOUBLE informada,$5::VARCHAR quadra,$6::DATE corte,$7::DOUBLE indice
), candidatos AS (
 SELECT t.logradouro,t.numero,substr(lpad(t.sql,11,'0'),1,6) q,t.area_m2,t.segmento,t.lat,t.lon,
 t.data_transacao,t.ano_mes_pag
 FROM itbi t CROSS JOIN entrada a
 WHERE t.data_transacao>=a.corte-INTERVAL 36 MONTH AND t.data_transacao<a.corte
 AND t.ano_mes_pag<strftime(a.corte,'%Y-%m') AND t.sql IS NOT NULL
 AND ((a.unidade IS NOT NULL AND lpad(t.sql,11,'0')=a.unidade AND t.area_m2>0 AND t.numero>0 AND t.logradouro IS NOT NULL)
 OR (a.unidade IS NULL AND t.numero=a.numero AND strip_accents(upper(t.logradouro))=a.rua))
), escolha AS (
 SELECT * FROM candidatos, (SELECT quadra FROM entrada) e WHERE quadra IS NULL OR q=quadra
 ORDER BY data_transacao DESC,ano_mes_pag DESC,strip_accents(upper(logradouro)),numero,area_m2,segmento,logradouro LIMIT 1
), alvos AS (
 SELECT 1 id,a.unidade,b.logradouro,b.numero,b.q,b.lat::DOUBLE y,b.lon::DOUBLE x,
 hash(strip_accents(upper(b.logradouro)),b.numero) predio,coalesce(a.informada,if(a.unidade IS NULL,NULL,b.area_m2)) area,
 a.corte,a.indice,b.segmento,(SELECT list(DISTINCT q ORDER BY q) FROM candidatos) alternativas,a.quadra
 FROM entrada a LEFT JOIN escolha b ON true
), viz AS (
 SELECT a.q origem,g.sq destino,pow((a.y-g.lat::DOUBLE)*110574,2)+
 pow((a.x-g.lon::DOUBLE)*111320*cos(radians(a.y)),2) d2
 FROM alvos a CROSS JOIN geo g WHERE d2<=490000
), base AS (
 SELECT t.logradouro,t.numero,lpad(t.sql,11,'0') unidade,hash(strip_accents(upper(t.logradouro)),t.numero) predio,
 substr(lpad(t.sql,11,'0'),1,6) q,t.data_transacao::DATE dia,t.area_m2 area,t.preco_m2 nominal,
 t.preco_m2::DOUBLE*i.f/a.indice valor
 FROM itbi t JOIN viz ON substr(lpad(t.sql,11,'0'),1,6)=destino
 CROSS JOIN entrada a LEFT JOIN ipca i ON strftime(t.data_transacao,'%Y-%m')=i.ym
 WHERE t.data_transacao>=a.corte-INTERVAL 36 MONTH AND t.data_transacao<a.corte
 AND t.ano_mes_pag<strftime(a.corte,'%Y-%m') AND t.mercado_ok AND t.segmento='apt_condominio'
 AND t.area_m2>0 AND t.preco_m2>0 AND t.sql IS NOT NULL AND (/*escala*/) IS NOT TRUE
), historico AS (
 SELECT * FROM base WINDOW w AS (PARTITION BY q)
 QUALIFY count(*) OVER w<5 OR valor/median(valor) OVER w BETWEEN 1./3 AND 3
), calculo AS (
 /*estatisticas*/
), amostra AS (
 SELECT b.dia::VARCHAR data_venda,b.area,b.nominal,b.valor,b.logradouro,b.numero,
 if(b.predio=a.predio AND b.q=a.q,'predio','entorno') origem_venda,
 b.area BETWEEN a.area*.75 AND a.area*1.25 parecida,d2,a.nivel,a.raio
 FROM calculo a JOIN viz ON a.q=origem JOIN historico b ON b.q=destino
 WHERE a.unidade IS DISTINCT FROM b.unidade
), lista AS (
 SELECT * FROM amostra WHERE (origem_venda='predio' AND (parecida OR nivel='predio'))
 OR (parecida AND d2<=raio*raio AND (nivel='raio' OR (nivel='mistura' AND origem_venda='entorno' AND
 hash(strip_accents(upper(logradouro)),numero)<>(SELECT predio FROM alvos))))
), saida AS (
 SELECT c.* EXCLUDE(predio,x,y,indice),estimativa*area valor_brl,
 CASE WHEN quadra IS NULL AND len(alternativas)>1 THEN 'escolha_quadra'
 WHEN q IS NULL THEN 'cadastro_ausente'
 WHEN unidade IS NOT NULL AND segmento IS DISTINCT FROM 'apt_condominio' THEN 'fora_do_dominio'
 WHEN area IS NULL OR area<=0 THEN 'informe_area'
 WHEN x IS NULL OR y IS NULL THEN 'sem_geolocalizacao'
 WHEN EXISTS(SELECT 1 FROM base WHERE valor IS NULL) THEN 'ipca_incompleto'
 WHEN estimativa IS NULL THEN 'amostra_insuficiente' ELSE 'ok' END estado,
 CASE WHEN n=0 THEN '0' WHEN n<=2 THEN n::VARCHAR WHEN n<=4 THEN '3-4' WHEN n<=9 THEN '5-9'
 WHEN n<=19 THEN '10-19' ELSE '20+' END || '/' || nivel grupo,
 (SELECT list(z) FROM (SELECT * EXCLUDE(parecida,d2,nivel,raio) FROM lista
 ORDER BY data_venda DESC,origem_venda,valor,area,logradouro,numero LIMIT 12) z) comparaveis,
 (SELECT first(z) FROM (SELECT data_venda,count(*) vendas,median(area) area,median(nominal) nominal,median(valor) corrigido
 FROM lista WHERE origem_venda='predio' GROUP BY data_venda ORDER BY data_venda DESC LIMIT 1) z) ultimo
 FROM calculo c
)
SELECT to_json(s)::VARCHAR resultado FROM saida s
