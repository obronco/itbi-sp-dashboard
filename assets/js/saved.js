import { cadastro, displaySQL } from "./cadastro.js";

const key = "itbi.enderecos.v1";
function normalize(row) {
  if (
    !row ||
    typeof row.logradouro !== "string" ||
    !row.logradouro.trim() ||
    !Number.isSafeInteger(row.numero) ||
    row.numero <= 0 ||
    row.numero === 99999
  )
    return null;
  const sq = String(row.sq || "");
  if (sq && !/^\d{6}$/.test(sq)) return null;
  const code = cadastro(String(row.cadastro || ""));
  if (row.cadastro && !code) return null;
  return { logradouro: row.logradouro, numero: row.numero, sq, cadastro: code };
}

function label(row) {
  return [
    row.logradouro + ", " + row.numero,
    row.sq && "Quadra " + row.sq,
    row.cadastro && "SQL " + displaySQL(row.cadastro),
  ]
    .filter(Boolean)
    .join(" · ");
}

export function setupSaved({ $, button, choose }) {
  let current;
  const modal = $("#saved"),
    list = $("#saved-list"),
    toggle = $("#save-address");
  const feedback = $("#saved-message");
  const error =
    "Não foi possível acessar os endereços salvos. Verifique as permissões de armazenamento do navegador.";
  function read() {
    const items = JSON.parse(localStorage.getItem(key) || "[]");
    return items.map(normalize).filter(Boolean);
  }
  function render() {
    let items;
    try {
      items = read();
    } catch {
      items = [];
      feedback.textContent = error;
    }
    $("#open-saved").textContent = "★ Salvos (" + items.length + ")";
    toggle.hidden = !current;
    const saved = current && items.some((row) => label(row) === label(current));
    toggle.textContent = saved
      ? "★ Remover dos salvos"
      : current?.cadastro
        ? "☆ Salvar unidade"
        : "☆ Salvar endereço";
    toggle.setAttribute("aria-pressed", String(!!saved));
    list.replaceChildren();
    if (!items.length)
      list.textContent = "Nenhum endereço salvo. Abra uma ficha e selecione a estrela para salvar.";
    for (const row of items) {
      const group = document.createElement("div");
      const open = button(label(row), () => {
        modal.close();
        choose(row);
        window.scrollTo(0, 0);
      });
      const remove = button("Remover", () => {
        update(row, false);
        $("#close-saved").focus();
      });
      remove.setAttribute("aria-label", "Remover " + label(row));
      group.append(open, remove);
      list.append(group);
    }
  }
  function update(row, add) {
    try {
      const next = read().filter((item) => label(item) !== label(row));
      if (add) next.unshift(row);
      localStorage.setItem(key, JSON.stringify(next));
      feedback.textContent = add ? "Salvo neste navegador." : "Removido dos salvos.";
      render();
    } catch {
      feedback.textContent = error;
    }
    $("#saved-error").textContent = feedback.textContent === error ? error : "";
  }
  toggle.onclick = () => update(current, toggle.getAttribute("aria-pressed") !== "true");
  $("#open-saved").onclick = () => {
    render();
    modal.showModal();
  };
  $("#close-saved").onclick = () => modal.close();
  window.addEventListener("storage", (e) => {
    if (!e.key || e.key === key) render();
  });
  return (row) => {
    current = normalize(row);
    feedback.textContent = "";
    render();
  };
}
