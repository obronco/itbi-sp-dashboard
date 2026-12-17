const RUA_ABBREV = {
  RUA: "R",
  AVENIDA: "AV",
  TRAVESSA: "TV",
  PRACA: "PC",
  ALAMEDA: "AL",
  ESTRADA: "ES",
  LARGO: "LG",
  PASSAGEM: "PS",
  PARQUE: "PQ",
  VIADUTO: "VD",
  DOUTOR: "DR",
  DOUTORA: "DRA",
  PROFESSOR: "PROF",
  PROFESSORA: "PROFA",
  PADRE: "PDE",
  CORONEL: "CEL",
  ENGENHEIRO: "ENG",
  SANTA: "STA",
  SANTO: "STO",
  SAO: "S",
  GENERAL: "GAL",
  CAPITAO: "CAP",
  SOLDADO: "SOLD",
  MINISTRO: "MIN",
  MONSENHOR: "MONS",
  VISCONDE: "VISC",
  TENENTE: "TTE",
  SARGENTO: "SARG",
  MAJOR: "MAJ",
  MARECHAL: "MAL",
  BRIGADEIRO: "BRIG",
  SENADOR: "SEN",
  ALMIRANTE: "ALM",
  CONSELHEIRO: "CONS",
  MARQUES: "MARQ",
  EMBAIXADOR: "EMB",
  DEPUTADO: "DEP",
  PRESIDENTE: "PRES",
  COMANDANTE: "COMTE",
  ARQUITETO: "ARQ",
  JORNALISTA: "JORN",
  GOVERNADOR: "GOV",
  VEREADOR: "VER",
  CARDEAL: "CARD",
  PREFEITO: "PREF",
};
export const RUA_STOPWORDS = new Set(["DE", "DA", "DO", "DOS", "DAS", "E"]);

// Each token → list of accepted spellings (full word and/or abbreviation)
function ruaTokens(raw) {
  const norm = raw
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toUpperCase()
    .replace(/[^A-Z0-9]+/g, " ")
    .replace(/\bNOSSA SENHORA\b/g, "NSRA")
    .trim();
  if (!norm) return [];
  return norm
    .split(" ")
    .filter((t) => !RUA_STOPWORDS.has(t))
    .map((t) => {
      const ab = RUA_ABBREV[t];
      return ab ? [t, ab] : [t];
    });
}

function ruaTokenPred(alts, fuzzy) {
  const ors = [];
  for (const a of alts) {
    if (/^\d+$/.test(a) || a.length <= 2) {
      ors.push(`w = '${a}'`);
      continue;
    }
    ors.push(`starts_with(w, '${a}')`);
    if (fuzzy && a.length >= 4) {
      const k = a.length >= 8 ? 2 : 1;
      ors.push(`(abs(length(w) - ${a.length}) <= ${k} AND damerau_levenshtein(w, '${a}') <= ${k})`);
    }
  }
  return `(${ors.join(" OR ")})`;
}

// Resolve the logradouro box to a set of streets, trying progressively looser
// matches: exact name → all words (any order, prefix) → typo-tolerant.
export async function resolveRua(raw, q, fmt) {
  const tokens = ruaTokens(raw);
  if (!tokens.length) return { sql: null, hint: "" };
  const allWords = (fuzzy) =>
    tokens.map((t) => `SELECT logradouro FROM rua_words WHERE ${ruaTokenPred(t, fuzzy)}`).join(" INTERSECT ");
  const tiers = [
    {
      label: "nome exato",
      sql: `${allWords(false)} INTERSECT SELECT logradouro FROM rua_words GROUP BY 1 HAVING count(*) = ${tokens.length}`,
    },
    { label: "contém as palavras", sql: allWords(false) },
    { label: "aproximado", sql: allWords(true) },
  ];
  for (const tier of tiers) {
    const [r] = await q(
      `SELECT count(*) AS n, list(logradouro ORDER BY logradouro)[1:5] AS ex FROM (${tier.sql})`,
    );
    if (r.n > 0) {
      const ex = [...r.ex].join(" · ");
      const more = r.n > 5 ? ` · +${fmt(r.n - 5)}` : "";
      return {
        sql: `logradouro IN (${tier.sql})`,
        hint: `Logradouro (${tier.label}, ${fmt(r.n)}): ${ex}${more}`,
      };
    }
  }
  return { sql: "false", hint: "Nenhum logradouro encontrado." };
}
