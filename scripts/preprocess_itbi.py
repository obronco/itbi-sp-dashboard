#!/usr/bin/env python3
"""
Preprocess ITBI São Paulo Excel files (last 5 years) into a clean, compact Parquet.

Adds quality flags and segments so the dashboard can default to market-like
slices (compra e venda, full transfer, unit-scale area) and treat offices
(uso 30 salas vs uso 31 prédios) correctly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import warnings
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa

warnings.filterwarnings("ignore", category=UserWarning)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
# One parquet per payment year + manifest.json: the dashboard loads the most
# recent year first and the rest in the background
OUT_DIR = ROOT / "parquet"
N_YEARS = 5  # the most recent downloaded years (see download_itbi.py)
MONTH_MAP = {
    "JAN": 1,
    "FEV": 2,
    "MAR": 3,
    "ABR": 4,
    "MAI": 5,
    "JUN": 6,
    "JUL": 7,
    "AGO": 8,
    "SET": 9,
    "OUT": 10,
    "NOV": 11,
    "DEZ": 12,
}

CANONICAL = [
    "sql",
    "logradouro",
    "numero",
    "complemento",
    "bairro",
    "referencia",
    "cep",
    "natureza",
    "valor_transacao",
    "data_transacao",
    "valor_venal",
    "proporcao",
    "valor_venal_prop",
    "base_calculo",
    "tipo_financiamento",
    "valor_financiado",
    "cartorio",
    "matricula",
    "situacao_sql",
    "area_terreno",
    "testada",
    "fracao_ideal",
    "area_construida",
    "uso",
    "desc_uso",
    "padrao",
    "desc_padrao",
    "acc",
]

RENAME = {
    "N° do Cadastro (SQL)": "sql",
    "Nome do Logradouro": "logradouro",
    "Número": "numero",
    "Complemento": "complemento",
    "Bairro": "bairro",
    "Referência": "referencia",
    "CEP": "cep",
    "Natureza de Transação": "natureza",
    "Valor de Transação (declarado pelo contribuinte)": "valor_transacao",
    "Data de Transação": "data_transacao",
    "Valor Venal de Referência": "valor_venal",
    "Proporção Transmitida (%)": "proporcao",
    "Valor Venal de Referência (proporcional)": "valor_venal_prop",
    "Base de Cálculo adotada": "base_calculo",
    "Tipo de Financiamento": "tipo_financiamento",
    "Valor Financiado": "valor_financiado",
    "Cartório de Registro": "cartorio",
    "Matrícula do Imóvel": "matricula",
    "Situação do SQL": "situacao_sql",
    "Área do Terreno (m2)": "area_terreno",
    "Testada (m)": "testada",
    "Fração Ideal": "fracao_ideal",
    "Área Construída (m2)": "area_construida",
    "Uso (IPTU)": "uso",
    "Descrição do uso (IPTU)": "desc_uso",
    "Padrão (IPTU)": "padrao",
    "Descrição do padrão (IPTU)": "desc_padrao",
    "ACC (IPTU)": "acc",
}

# IPTU uso → analysis segment
USO_SEGMENTO = {
    20: "apt_condominio",
    21: "predio_apt_nao_condo",
    22: "predio_apt_misto",
    24: "garagem_residencial",
    25: "flat_residencial",
    10: "residencia",
    12: "residencia_coletiva",
    14: "residencia_mista",
    30: "sala_condominio",  # office unit — primary office interest
    31: "predio_escritorio",  # non-condo office building
    32: "predio_misto_nao_res",
    40: "loja",
    41: "loja_condominio",
    42: "loja_residencia",
    23: "garagem_escritorio",
    0: "terreno",
    50: "industria",
    51: "deposito",
    60: "oficina",
    80: "hotel",
    85: "flat_comercial",
    71: "escola",
}

# Area bands (m²) where valor/area is meaningful as unit (or small-building) R$/m²
AREA_BANDS = {
    "sala_condominio": (20, 500),
    "loja_condominio": (15, 400),
    "apt_condominio": (20, 600),
    "flat_residencial": (20, 200),
    "flat_comercial": (20, 200),
    "garagem_residencial": (8, 50),
    "garagem_escritorio": (8, 50),
    "residencia": (30, 800),
    "residencia_coletiva": (30, 800),
    "residencia_mista": (30, 1000),
    "predio_escritorio": (50, 2000),  # only for full-transfer small/medium
    "predio_apt_nao_condo": (50, 2000),
    "predio_apt_misto": (50, 2000),
    "predio_misto_nao_res": (50, 2000),
    "loja": (15, 800),
    "loja_residencia": (30, 1000),
    "terreno": (150, 50_000),  # area_terreno, not area_construida — see enrich()
    "industria": (200, 40_000),
    "deposito": (40, 20_000),
    "escola": (150, 40_000),
    "oficina": (50, 3_500),
    "hotel": (50, 20_000),
    "default": (20, 600),
}

# Bairro values that are really complemento / building parts
# Bairro values that are really complemento / building / unit labels
BAIRRO_LIXO_RE = re.compile(
    r"^(?:"
    r"TORRE|BLOCO|BL\.?|"
    r"AP|APTO|APT|"
    r"SALA|SL\.?|ESCRIT(?:ORIO)?|ESCR\.?|"
    r"LJ\.?|LOJA|SOBRELOJA|SLJ|"
    r"CJ\.?|CONJ(?:UNTO)?|"
    r"ANDAR|AN\.?|PAV(?:IMENTO)?|"
    r"COBERTURA|COB\.?|DUPLEX|TRIPLEX|COBERT|"
    r"CASA|CS\.?|FUNDOS|FD\.?|"
    r"BOX|VAGA|VAGAS|VG\.?|"
    r"DEPOSITO|DEP\.?|"
    r"ED(?:IFICIO)?\.?|EDIF(?:ICIO)?\.?|"
    r"CONDOMINIO|COND\.?|"
    r"UNIDADE|UH\.?|APTOS?"
    r")\b"
    r"|\b(?:VAGAS?|DUPLEX|TRIPLEX)\b"
    r"|^[\d\s\.\-/]+$"
    r"|\d\s*VAGAS?",
    re.IGNORECASE,
)

# Light normalization of common neighborhood spellings (after junk filter)
BAIRRO_NORM = {
    "JD PAULISTA": "JARDIM PAULISTA",
    "JD. PAULISTA": "JARDIM PAULISTA",
    "JARDIM PAULISTA": "JARDIM PAULISTA",
    "ITAIM": "ITAIM BIBI",
    "ITAIM BIBI": "ITAIM BIBI",
    "ITAIM  BIBI": "ITAIM BIBI",
    "CHACARA ITAIM": "ITAIM BIBI",
    "JD AMERICA": "JARDIM AMERICA",
    "JD. AMERICA": "JARDIM AMERICA",
    "VILA OLIMPIA": "VILA OLIMPIA",
    "VL OLIMPIA": "VILA OLIMPIA",
    "VL. OLIMPIA": "VILA OLIMPIA",
    "BROOKLIN PAULISTA": "BROOKLIN",
    "BROOKLIN NOVO": "BROOKLIN",
}

# Dropped before enrich() — not used to derive anything downstream.
# valor_venal_prop and base_calculo follow from what is kept (venal ×
# proporção; the larger of that and the declared value).
DROP_COLS = [
    "referencia",
    "cartorio",
    "matricula",
    "situacao_sql",
    "testada",
    "acc",
    "valor_venal_prop",
    "base_calculo",
]

# Dropped after enrich() — needed there (area_construida / area_terreno →
# area_m2; bairro_raw → bairro) but area_m2 already carries them.
POST_ENRICH_DROP_COLS = ["bairro_raw", "area_construida", "area_terreno"]


def clean_cep(s: pd.Series) -> pd.Series:
    s = s.astype(str).str.replace(r"\D", "", regex=True)
    s = s.str.zfill(8).str.slice(0, 8)
    valid = s.str.match(r"^\d{8}$") & (s != "00000000")
    return s.where(valid, other=pd.NA)


def _numero_br(v):
    """
    One cell → float. Sheets are read with dtype=object, so a cell is either
    a number Excel stored as such (573915.07 — keep it) or text in Brazilian
    format ("573.915,07", "1.234"). Stripping dots from a float's str() is
    what once turned R$ 573.915,07 into R$ 57.391.507.
    """
    if v is None or isinstance(v, bool):
        return np.nan
    if isinstance(v, (int, float, np.integer, np.floating)):
        return float(v)
    t = re.sub(r"[^\d,.\-]", "", str(v))
    if not t:
        return np.nan
    if "," in t:  # 1.234,56
        t = t.replace(".", "").replace(",", ".")
    elif t.count(".") > 1 or re.fullmatch(r"-?\d{1,3}\.\d{3}", t):  # 1.234.567 / 1.234
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return np.nan


def to_numeric(s: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(s):
        return pd.to_numeric(s, errors="coerce")
    return pd.to_numeric(s.map(_numero_br), errors="coerce")


def clean_bairro(s: pd.Series) -> pd.Series:
    """Keep only values that look like real neighborhood names."""
    out = s.astype("string").str.strip()
    out = out.replace({"": pd.NA, "nan": pd.NA, "None": pd.NA, "<NA>": pd.NA})
    # collapse internal whitespace
    out = out.str.replace(r"\s+", " ", regex=True)
    bad = out.notna() & out.str.contains(BAIRRO_LIXO_RE, na=False)
    bad = bad | (out.str.len() < 3)
    out = out.mask(bad, other=pd.NA)
    # normalize known aliases
    upper = out.str.upper()
    mapped = upper.map(BAIRRO_NORM)
    out = mapped.fillna(out)
    return out


def map_segmento(uso: pd.Series) -> pd.Series:
    return uso.map(USO_SEGMENTO).fillna("outros").astype("string")


def normalize_proporcao_pct(proporcao: pd.Series) -> pd.Series:
    """
    "Proporção Transmitida (%)" is a percentage in every year's sheet (100 =
    the whole property, 0.01 = 0.01%): 100 × venal proporcional / venal
    matches it on every row checked (2008, 2016, 2021, 2025). Out of
    (0, 100] → NA.
    """
    p = pd.to_numeric(proporcao, errors="coerce").astype("float64")
    return p.where((p > 0) & (p <= 100))


def area_band_ok(segmento: pd.Series, area: pd.Series) -> pd.Series:
    ok = pd.Series(False, index=segmento.index)
    area = pd.to_numeric(area, errors="coerce")
    for seg, (lo, hi) in AREA_BANDS.items():
        if seg == "default":
            continue
        m = segmento == seg
        ok = ok | (m & area.between(lo, hi))
    # fallback for unlisted segments
    lo, hi = AREA_BANDS["default"]
    m = ~segmento.isin([s for s in AREA_BANDS if s != "default"])
    ok = ok | (m & area.between(lo, hi))
    return ok.fillna(False)


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    """Derived quality fields and segments."""
    df = df.copy()

    # --- bairro ---
    df["bairro_raw"] = df["bairro"].astype("string")
    df["bairro"] = clean_bairro(df["bairro_raw"])

    # --- ownership / natureza ---
    nat = df["natureza"].astype("string").fillna("")
    df["is_compra_venda"] = nat.str.contains("Compra e venda", case=False, na=False)

    df["proporcao_pct"] = normalize_proporcao_pct(df["proporcao"])
    df["is_transferencia_total"] = df["proporcao_pct"].between(99, 101)

    # --- segment ---
    df["segmento"] = map_segmento(df["uso"])

    # --- area & price ---
    # Land parcels carry area in area_terreno, not area_construida (which is
    # ~always null/0 for terreno) — use the field that actually has the data.
    area_construida = pd.to_numeric(df["area_construida"], errors="coerce").replace(0, np.nan)
    area_terreno = pd.to_numeric(df["area_terreno"], errors="coerce").replace(0, np.nan)
    is_terreno = df["segmento"] == "terreno"
    area = area_construida.where(~is_terreno, area_terreno)
    df["area_m2"] = area
    df["area_util_ok"] = area_band_ok(df["segmento"], area)

    # Raw R$/m² only when area is in segment band (avoids building-scale SQL)
    preco = df["valor_transacao"] / area
    preco = preco.where(df["area_util_ok"])
    preco = preco.where((preco >= 100) & (preco <= 150_000))
    df["preco_m2"] = preco.round(2)

    # Market-analysis ready: compra e venda + full transfer + usable unit area + price
    df["mercado_ok"] = (
        df["is_compra_venda"]
        & df["is_transferencia_total"]
        & df["area_util_ok"]
        & df["preco_m2"].notna()
    )

    # Office convenience flags
    df["is_sala_escritorio"] = df["segmento"] == "sala_condominio"
    df["is_predio_escritorio"] = df["segmento"] == "predio_escritorio"

    return df


def dedup_transactions(df: pd.DataFrame) -> pd.DataFrame:
    """
    Drop exact re-published DTI rows: same property (sql), same transaction
    date, same declared value, same street — appearing more than once, either
    within one monthly sheet or re-listed across sheets. Rows without a sql
    (kept when at least logradouro is present) are left untouched since
    identity can't be verified for them.
    """
    key = ["sql", "data_transacao", "valor_transacao", "logradouro"]
    has_sql = df["sql"].notna()
    with_sql = df.loc[has_sql].drop_duplicates(subset=key, keep="first")
    without_sql = df.loc[~has_sql]
    return pd.concat([with_sql, without_sql], ignore_index=True)


def process_sheet(df: pd.DataFrame, year: int, month: int) -> pd.DataFrame:
    df = df.rename(columns=lambda c: str(c).strip() if c is not None else c)
    df = df.dropna(how="all")
    if df.empty:
        return pd.DataFrame()

    # Same 28 columns in every year, but headers occasionally carry a typo
    # (2020 labels "Descrição do padrão (IPTU)" as a second "ACC (IPTU)",
    # which pandas reads as "ACC (IPTU).1"). Trust the position when only a
    # couple of names are off.
    expected = list(RENAME.keys())
    if len(df.columns) == len(expected):
        off = [i for i, (a, b) in enumerate(zip(df.columns, expected)) if a != b]
        if 0 < len(off) <= 2:
            print(f"(header fix: {[df.columns[i] for i in off]} → {[expected[i] for i in off]}) ", end="")
            df.columns = expected

    df = df.rename(columns={k: v for k, v in RENAME.items() if k in df.columns})

    keep = [c for c in CANONICAL if c in df.columns]
    df = df[keep].copy()
    for c in CANONICAL:
        if c not in df.columns:
            df[c] = np.nan
    df = df[CANONICAL]

    df["sql"] = df["sql"].astype(str).str.replace(r"\D", "", regex=True).str.strip()
    df.loc[df["sql"].isin(["", "nan", "None", "0"]), "sql"] = pd.NA

    for col in [
        "logradouro",
        "complemento",
        "bairro",
        "referencia",
        "natureza",
        "tipo_financiamento",
        "cartorio",
        "situacao_sql",
        "desc_uso",
        "desc_padrao",
    ]:
        df[col] = (
            df[col]
            .astype(str)
            .str.strip()
            .replace({"nan": None, "None": None, "": None, "<NA>": None})
        )

    df["cep"] = clean_cep(df["cep"])

    for col in [
        "numero",
        "valor_transacao",
        "valor_venal",
        "proporcao",
        "valor_venal_prop",
        "base_calculo",
        "valor_financiado",
        "area_terreno",
        "testada",
        "fracao_ideal",
        "area_construida",
        "uso",
        "padrao",
        "acc",
        "matricula",
    ]:
        df[col] = to_numeric(df[col])

    df["data_transacao"] = pd.to_datetime(df["data_transacao"], errors="coerce")

    df["ano_pag"] = year
    df["mes_pag"] = month
    df["ano_mes_pag"] = f"{year}-{month:02d}"

    mask = (
        df["valor_transacao"].notna()
        & (df["valor_transacao"] > 1000)
        & (df["valor_transacao"] < 500_000_000)
        & (df["sql"].notna() | df["logradouro"].notna())
    )
    df = df.loc[mask].copy()
    if df.empty:
        return df

    df = df.drop(columns=[c for c in DROP_COLS if c in df.columns], errors="ignore")
    df = enrich(df)
    df = df.drop(columns=[c for c in POST_ENRICH_DROP_COLS if c in df.columns], errors="ignore")
    return df


def write_parquet(df: pd.DataFrame, path: Path) -> None:
    """
    Sort rows by fiscal block (first 6 SQL digits), street, number and date
    before writing: neighbouring rows then share streets, CEPs, bairros and
    SQL prefixes, which compresses far better. DuckDB's writer with zstd-19
    gets 23 MB → ~13 MB on the same data (pyarrow's, ~16 MB). The dashboard
    downloads the whole file, so its size is the first-load time. Row groups
    of 100k rows leave room for selective reads later.
    """
    con = duckdb.connect()
    con.register("rows", pa.Table.from_pandas(df, preserve_index=False))
    con.sql(f"""
        COPY (
            SELECT * FROM rows
            ORDER BY substr(lpad(sql, 11, '0'), 1, 6), logradouro, numero, data_transacao
        ) TO '{path}' (FORMAT parquet, COMPRESSION zstd, COMPRESSION_LEVEL 19, ROW_GROUP_SIZE 100000)
    """)
    con.close()


def write_partitions(full: pd.DataFrame, out_dir: Path) -> None:
    """One sorted parquet per payment year (ano_pag) in out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for y in sorted(full["ano_pag"].unique(), reverse=True):
        write_parquet(full.loc[full["ano_pag"] == y], out_dir / f"itbi_{int(y)}.parquet")


IPCA_INDEX = ROOT / "ref" / "ipca_index.json"  # committed; refreshed by update_ipca.py


def ipca_factors() -> dict | None:
    """
    Per-month factor that brings a value from that month to the latest IPCA
    month's prices, from the committed index (no network at build time).
    Months from the Real onwards (1994-07); None if the file is missing.
    """
    if not IPCA_INDEX.exists():
        print(f"WARNING: {IPCA_INDEX} missing — dashboard will offer nominal values only")
        return None
    index = json.loads(IPCA_INDEX.read_text())["index"]
    base = max(index)
    return {
        "base": base,
        "source": "IBGE — IPCA, número-índice (SIDRA tabela 1737)",
        "factors": {m: round(index[base] / v, 6) for m, v in sorted(index.items()) if m >= "1994-07"},
    }


def pipeline_version() -> str:
    """
    Hash of the scripts that shape the per-year files (the same ones in the
    CI cache key). The deploy uses it to tell whether a copy of a year built
    elsewhere (the live site, the `dados` release) is current.
    """
    h = hashlib.sha256()
    for name in ("download_itbi.py", "preprocess_itbi.py"):
        h.update((ROOT / "scripts" / name).read_bytes())
    return h.hexdigest()[:12]


def build_manifest(out_dir: Path) -> dict:
    """
    manifest.json for every itbi_YYYY.parquet in out_dir, newest first; the
    N_YEARS most recent are the dashboard's default (the rest load on
    demand). Also writes ipca.json for the inflation-adjusted view.
    """
    files = sorted(out_dir.glob("itbi_*.parquet"), reverse=True)
    if not files:
        raise SystemExit(f"No itbi_*.parquet in {out_dir}")
    con = duckdb.connect()
    entries = []
    for i, f in enumerate(files):
        rows, dmax, ymax = con.sql(
            f"SELECT count(*), strftime(max(data_transacao), '%Y-%m-%d'), max(ano_mes_pag) FROM read_parquet('{f}')"
        ).fetchall()[0]
        entries.append({"year": int(f.stem.split("_")[1]), "file": f.name, "rows": rows,
                        "bytes": f.stat().st_size, "default": i < N_YEARS, "_dmax": dmax, "_ymax": ymax})
    manifest = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pipeline": pipeline_version(),
        "max_data_transacao": max(e.pop("_dmax") for e in entries),
        "max_ano_mes_pag": max(e.pop("_ymax") for e in entries),
        "years": entries,
        "ipca": None,
    }
    ipca = ipca_factors()
    if ipca:
        (out_dir / "ipca.json").write_text(json.dumps(ipca))
        manifest["ipca"] = {"file": "ipca.json", "base": ipca["base"]}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


def process_year(year: int, data_dir: Path = DATA_DIR) -> pd.DataFrame:
    path = data_dir / f"itbi_{year}.xlsx"
    print(f"Processing {path.name} ...")
    xl = pd.ExcelFile(path, engine="openpyxl")
    frames = []
    for sheet in xl.sheet_names:
        m = re.match(
            r"^(JAN|FEV|MAR|ABR|MAI|JUN|JUL|AGO|SET|OUT|NOV|DEZ)-(\d{4})$", sheet
        )
        if not m:
            continue
        month = MONTH_MAP[m.group(1)]
        y = int(m.group(2))
        if y != year:
            continue
        print(f"  sheet {sheet} ...", end=" ", flush=True)
        try:
            df = pd.read_excel(xl, sheet_name=sheet, header=0, dtype=object)
            has_header = any(
                ("Cadastro" in str(c)) or ("SQL" in str(c)) or (str(c) == "sql")
                for c in df.columns
            )
            if not has_header:
                df = pd.read_excel(xl, sheet_name=sheet, header=None, dtype=object)
                if df.shape[1] >= 28:
                    df = df.iloc[:, :28].copy()
                    df.columns = list(RENAME.keys())
                else:
                    print(f"unexpected cols={df.shape[1]}")
                    continue
            cleaned = process_sheet(df, year, month)
            print(f"{len(cleaned):,} rows")
            if not cleaned.empty:
                frames.append(cleaned)
        except Exception as e:
            print(f"ERROR: {e}")
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--years", default="recent",
                    help="'recent' (default: the 5 most recent downloaded years) or a range like 2006-2021")
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR)
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    ap.add_argument("--manifest", type=Path, metavar="DIR",
                    help="only (re)write manifest.json + ipca.json for the per-year files in DIR")
    ap.add_argument("--repartition", type=Path, metavar="PARQUET",
                    help="skip the Excel files: split an existing single parquet into per-year files")
    args = ap.parse_args()

    if args.manifest:
        m = build_manifest(args.manifest)
        print(f"{args.manifest}/manifest.json: {len(m['years'])} years, default "
              f"{[e['year'] for e in m['years'] if e['default']]}, IPCA base {m['ipca'] and m['ipca']['base']}")
        return
    if args.repartition:
        write_partitions(pd.read_parquet(args.repartition), args.out_dir)
        build_manifest(args.out_dir)
        return

    found = sorted(int(m.group(1)) for p in args.data_dir.glob("itbi_*.xlsx")
                   if (m := re.fullmatch(r"itbi_(\d{4})", p.stem)))
    if args.years == "recent":
        years = found[-N_YEARS:]
    else:
        lo, _, hi = args.years.partition("-")
        years = [y for y in found if int(lo) <= y <= int(hi or lo)]
    print(f"Years: {years}")
    all_frames = []
    for y in years:
        df = process_year(y, args.data_dir)
        if not df.empty:
            all_frames.append(df)
            print(f"  year {y}: {len(df):,} clean rows")

    if not all_frames:
        raise SystemExit("No data produced — check downloads")

    full = pd.concat(all_frames, ignore_index=True)

    n_before = len(full)
    full = dedup_transactions(full)
    n_dropped = n_before - len(full)
    print(f"\nDedup: dropped {n_dropped:,} duplicate rows ({100 * n_dropped / n_before:.1f}%)")

    str_cols = [
        "sql",
        "cep",
        "logradouro",
        "complemento",
        "bairro",
        "natureza",
        "tipo_financiamento",
        "ano_mes_pag",
        "segmento",
    ]
    for c in str_cols:
        if c in full.columns:
            full[c] = full[c].astype("string")

    bool_cols = [
        "is_compra_venda",
        "is_transferencia_total",
        "area_util_ok",
        "mercado_ok",
        "is_sala_escritorio",
        "is_predio_escritorio",
    ]
    for c in bool_cols:
        if c in full.columns:
            full[c] = full[c].astype("boolean")

    # Guide fields (valor venal de referência, valor financiado, fração ideal,
    # uso/padrão do IPTU): whole reais and small ints keep them ~25% of the
    # file instead of ~35%.
    for c in ["valor_venal", "valor_financiado"]:
        full[c] = full[c].round().astype("Int64")
    for c in ["uso", "padrao"]:
        full[c] = full[c].round().astype("Int16")
    full["fracao_ideal"] = full["fracao_ideal"].astype("float32")
    for c in ["desc_uso", "desc_padrao"]:
        full[c] = full[c].astype("string")

    write_partitions(full, args.out_dir)
    manifest = build_manifest(args.out_dir)
    print(f"\nFinal: {args.out_dir}/  rows={len(full):,}  (data até {manifest['max_data_transacao']})")
    for e in manifest["years"]:
        print(f"  {e['year']}: {e['rows']:>8,} rows  {e['bytes'] / 1e6:5.1f} MB{'  (default)' if e['default'] else ''}")
    print("\nsegmento counts:")
    print(full["segmento"].value_counts().head(15).to_string())
    print(
        f"\nmercado_ok: {full['mercado_ok'].sum():,} "
        f"({100 * full['mercado_ok'].mean():.1f}%)"
    )
    print(
        f"sala_condominio mercado_ok: "
        f"{full.loc[full['is_sala_escritorio'] & full['mercado_ok']].shape[0]:,}"
    )
    print(
        f"predio_escritorio mercado_ok: "
        f"{full.loc[full['is_predio_escritorio'] & full['mercado_ok']].shape[0]:,}"
    )


if __name__ == "__main__":
    main()
