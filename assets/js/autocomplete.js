import { cadastro, displaySQL, unitPredicate } from "./cadastro.js";
import { resolveRua } from "./search.js";
export function setupSearch({ input, list, q, fmt, select }) {
  let timer,
    version = 0,
    recent = [];
  try {
    recent = JSON.parse(sessionStorage.getItem("buscas") || "[]");
  } catch {}
  function save(items) {
    recent = items;
    try {
      sessionStorage.setItem("buscas", JSON.stringify(items));
    } catch {}
  }
  function close() {
    version++;
    clearTimeout(timer);
    list.hidden = true;
  }
  function option(label, action) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = label;
    btn.onclick = () => {
      close();
      action();
    };
    list.append(btn);
  }
  function choose(row) {
    close();
    save([row, ...recent.filter((r) => r.label !== row.label)].slice(0, 6));
    select(row);
  }
  async function suggest(submit = false) {
    const id = ++version;
    const raw = input.value.trim();
    list.replaceChildren();
    list.hidden = false;
    if (!raw) {
      recent.forEach((row) => option("Recente · " + row.label, () => choose(row)));
      if (recent.length) option("Limpar histórico", () => save([]));
      else list.hidden = true;
      return;
    }
    list.textContent = "Buscando…";
    const code = cadastro(raw);
    if (code) {
      const rows = await q(`SELECT logradouro,numero,sq,any_value(distrito) distrito,
        arg_max(complemento,data_transacao) complemento FROM v_base WHERE ${unitPredicate(code)}
        GROUP BY 1,2,3 ORDER BY max(data_transacao) DESC LIMIT 8`);
      if (id !== version) return;
      list.textContent = rows.length
        ? ""
        : "SQL não encontrado nos anos carregados. Confira os dígitos ou inclua anos anteriores em Filtros. A base contém apenas transações de ITBI.";
      for (const row of rows) {
        row.cadastro = code;
        row.label = ["SQL " + displaySQL(code), row.logradouro, row.numero, row.complemento, row.distrito]
          .filter(Boolean)
          .join(" · ");
        option(row.label, () => choose(row));
      }
      if (submit && rows.length === 1) choose(rows[0]);
      else if (submit) list.querySelector("button")?.focus();
      return;
    }
    if (/^SQL/i.test(raw) || (/^[0-9. -]{9,}$/.test(raw) && !/^\d{5}-\d{3}$/.test(raw))) {
      list.textContent = "Confira o SQL do IPTU, incluindo o dígito final.";
      return;
    }
    const cep = /^\d{5}-?\d{0,3}$/.test(raw) ? raw.replace("-", "") : "";
    const [, street, num] = raw.match(/^(.*?)[,\s]+(\d+)$/) || [null, raw, ""];
    const match = cep ? null : await resolveRua(street, q, fmt);
    if (id !== version) return;
    const condition = cep ? `cep LIKE '${cep}%'` : match.sql || "false";
    const rows =
      await q(`SELECT logradouro,${num || cep ? "numero,sq,distrito" : "null as numero,null as sq,null as distrito"},count(*) n
      FROM v_base WHERE (${condition}) ${num ? "AND numero = " + Number(num) : ""}
      GROUP BY 1,2,3,4 ORDER BY upper(logradouro) = '${street.toUpperCase().replaceAll("'", "''")}' DESC,n DESC,logradouro,numero,sq LIMIT 8`);
    if (id !== version) return;
    list.textContent = rows.length ? "" : "Nenhum endereço encontrado. Confira a grafia ou tente o CEP.";
    if (cep && rows.length) option("CEP · " + cep, () => choose({ cep, label: cep }));
    for (const row of rows) {
      row.label = [row.logradouro, row.numero, row.distrito, row.sq && "quadra " + row.sq]
        .filter(Boolean)
        .join(", ");
      option((row.numero ? "Endereço" : "Rua") + " · " + row.label, () => choose(row));
    }
    if (submit && rows.length === 1 && !cep && rows[0].logradouro.toUpperCase() === street.toUpperCase())
      choose(rows[0]);
    else if (submit) list.querySelector("button")?.focus();
  }
  function schedule() {
    close();
    timer = setTimeout(
      () =>
        suggest().catch((err) => {
          console.error(err);
          list.textContent = "Tente buscar novamente.";
        }),
      200,
    );
  }
  input.disabled = false;
  input.onfocus = schedule;
  input.oninput = schedule;
  input.form.onsubmit = (e) => {
    e.preventDefault();
    close();
    suggest(true);
  };
  input.form.onfocusout = (e) => {
    if (!input.form.contains(e.relatedTarget)) close();
  };
  input.form.onkeydown = (e) => {
    const buttons = [input, ...list.querySelectorAll("button")];
    if (e.key === "Escape") {
      input.focus();
      close();
      e.preventDefault();
    }
    if (["ArrowDown", "ArrowUp"].includes(e.key)) {
      e.preventDefault();
      buttons[
        (buttons.indexOf(e.target) + (e.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length
      ].focus();
    }
  };
  return () => {
    if (document.activeElement === input) schedule();
  };
}
