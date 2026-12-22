import { cadastro } from "./cadastro.js";
const sorts = { data: "data_transacao", valor: "valor_transacao", area: "area_m2", m2: "preco_m2" };
export function initialState(params) {
  const regional = ["raio", "centro", "dist", "sub", "bairro", "mapa"].some((k) => params.has(k));
  const legacy = !params.has("view");
  const view = ["inicio", "imovel", "mapa", "transacoes"].includes(params.get("view"))
    ? params.get("view")
    : regional
      ? "mapa"
      : params.size
        ? "transacoes"
        : "inicio";
  return {
    view,
    legacy,
    modelo: params.get("modelo"), areaAlvo: params.get("area_iptu_m2"), edicao: params.get("edicao"),
    cadastro: cadastro(params.get("sql")),
    exact: params.get("exato") === "1",
    block: params.get("quadra"),
    distance: [300, 500, 1000, 2000].includes(+params.get("comparar")) ? +params.get("comparar") : 500,
    page: Math.max(1, parseInt(params.get("pagina"), 10) || 1),
    sort: Object.hasOwn(sorts, params.get("ordem")) ? params.get("ordem") : "data",
    asc: params.get("dir") === "asc",
    generation: 0,
  };
}
export function ordering({ sort, asc }) {
  return `${sorts[sort]} ${asc ? "ASC" : "DESC"} NULLS LAST, sql, data_transacao, valor_transacao, rowid`;
}
export const safe = (value) =>
  String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll('"', "&quot;");
