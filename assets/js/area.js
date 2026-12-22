const starts = [0, 30, 40, 60, 90, 120, 200, 300];
export const bands = starts.map((min, i) => {
  const max = starts[i + 1];
  const label = !min ? "Menos de 30" : max ? `${min} a <${max}` : "300 ou mais";
  return { min, max, label: label + " m²" };
});

export function areaCondition(expr, values) {
  const clauses = bands.filter(({ min }) => values.includes(String(min))).map(({ min, max }) =>
    `(${expr} ${min ? ">= " + min : "> 0"}${max ? " AND " + expr + " < " + max : ""})`);
  return clauses.length ? "(" + clauses.join(" OR ") + ")" : "";
}

export function setupAreaDraft(panel) {
  const select = panel.querySelector("select");
  const [low, high] = panel.querySelectorAll("input");
  const choices = panel.querySelector(".area-choices");
  function sync() {
    high.setCustomValidity(low.value && high.value && +low.value > +high.value
      ? "A área máxima deve ser maior ou igual à mínima." : "");
    for (const option of select.options)
      choices.children[option.index].setAttribute("aria-pressed", String(option.selected));
  }
  for (const option of select.options) {
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.textContent = option.textContent;
    toggle.onclick = () => {
      low.value = high.value = "";
      option.selected = !option.selected;
      sync();
    };
    choices.append(toggle);
  }
  low.oninput = high.oninput = () => {
    select.selectedIndex = -1;
    sync();
  };
  panel.querySelector(".clear-area").onclick = () => {
    low.value = high.value = "";
    select.selectedIndex = -1;
    sync();
  };
  sync();
  return () => low.reportValidity() && high.reportValidity();
}
