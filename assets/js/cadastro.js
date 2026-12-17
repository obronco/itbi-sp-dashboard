// São Paulo SQL: setor (3), quadra (3), lote (4), dígito (1).
// A bare 8-digit number remains a CEP. Prefix a shorter SQL with "SQL".
export function cadastro(raw = "") {
  const text = (raw || "").trim();
  if (!/^(?:SQL\s*:?\s*)?[\d.\s-]+$/i.test(text)) return "";
  const digits = text.replace(/\D/g, "");
  if (!digits || digits.length > 11 || !Number(digits)) return "";
  if (digits.length < 9 && !/^SQL/i.test(text) && !text.includes(".")) return "";
  return digits.padStart(11, "0");
}

export function displaySQL(code) {
  return code.replace(/^(\d{3})(\d{3})(\d{4})(\d)$/, "$1.$2.$3-$4");
}

export function unitPredicate(code) {
  if (!/^\d{11}$/.test(code)) throw new Error("SQL inválido");
  return `(length(sql) <= 11 AND lpad(sql,11,'0') = '${code}')`;
}
