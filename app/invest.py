"""Investimentos e patrimônio (`/v2/investments`): posições, rendimentos mês a mês, aplicações e resgates."""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from fastapi import APIRouter, Depends

from app import planner as pl
from app.database import supabase_client
from app.mobile import _rows, _user_id

router = APIRouter(prefix="/v2", tags=["investimentos"])

EARNING_WORDS = ("rendiment", "rentab", "juros", "remunera")
MONTHS = 12
MAX_MOVES = 400
# O que buscar além dos lançamentos já classificados como investimento (a Pluggy classifica as caixinhas como
# transferência, gasto ou entrada, conforme o mês).
_CANDIDATES = ",".join(["transaction_nature.eq.investment_transfer"] + [
    f"{column}.ilike.{start}*" for column in ("description", "original_description") for start in ("Dinheiro ", "Aplica", "Resgate")])


def flow_kind(tx: dict, investment_accounts=frozenset()) -> str | None:
    """Rendimento, aplicação (dinheiro saindo da conta para guardar) ou resgate (voltando). Nulo: não é nada disso.

    O mesmo aporte costuma chegar em dobro, e só um lado conta: o do extrato da conta. O outro é a conta do próprio
    investimento ("Transação", com o sinal trocado) ou, no Mercado Pago, uma linha igual sem o nome da caixinha
    ("Dinheiro reservado" entrando ao lado de "Dinheiro reservado VIAGEM" saindo).
    """
    if str(tx.get("financial_account_id")) in investment_accounts:
        return None
    income = tx.get("transaction_type") == "income"
    invested = tx.get("transaction_nature", "investment_transfer") == "investment_transfer"
    texts = [pl.fold(tx.get(key)) for key in ("original_description", "description")]
    if invested and income and any(word in text for text in texts for word in EARNING_WORDS):
        return "earning"
    if any(pl.PUT_AWAY.match(text) for text in texts):
        return None if income else "application"
    if any(pl.TAKEN_BACK.match(text) for text in texts):
        return "withdrawal" if income else None
    return ("withdrawal" if income else "application") if invested else None


def _transfers(user_id: str) -> list[dict]:
    rows, offset = [], 0
    while True:
        page = (supabase_client.table("transactions")
                .select("id,description,original_description,amount_cents,transaction_type,transaction_nature,"
                        "transaction_date,financial_account_id")
                .eq("user_id", user_id).or_(_CANDIDATES)
                .order("transaction_date", desc=True).range(offset, offset + 999).execute().data or [])
        rows.extend(page)
        if len(page) < 1000:
            return rows
        offset += 1000


def _rate_label(raw: dict) -> str | None:
    rate, kind = raw.get("rate"), raw.get("rateType")
    if rate is None:
        return None
    value = f"{float(rate):g}".replace(".", ",")
    return f"{value}% {kind}" if kind else f"{value}% a.a."


def _day(value) -> str | None:
    return str(value)[:10] if value else None


def _kind_of(row: dict) -> str:
    return str(row.get("type", "")).upper()


def _institution(account: dict) -> str:
    name = account.get("name") or ""
    inst = account.get("institution_name") or ""
    # Conexões pelo MeuPluggy chegam com a instituição "MeuPluggy"; o nome da conta diz o banco de verdade.
    return name if inst.lower() == "meupluggy" and name else inst


def reserved_positions(accounts: list[dict]) -> list[dict]:
    """Caixinhas/cofrinhos: o banco informa dentro da conta corrente (`bankData.reservedBalances`), não como investimento."""
    out = []
    for account in accounts:
        if _kind_of(account) != "BANK":
            continue
        bank_data = (account.get("raw_payload") or {}).get("bankData") or {}
        for reserve in bank_data.get("reservedBalances") or []:
            amounts = reserve.get("availableAmounts") or []
            cents = sum(round(float(a.get("amount") or 0) * 100) for a in amounts)
            if cents <= 0:
                continue
            pay = (amounts[0].get("remuneration") or {}) if amounts else {}
            pct = pay.get("postFixedIndexerPercentage")
            rate = f"{round(float(pct) * 100):d}% {pay.get('indexer') or 'CDI'}" if pct else None
            out.append({"id": str(reserve.get("identification") or f"{account['id']}:{reserve.get('name')}"),
                        "name": capitalize_name(reserve.get("name") or "Caixinha"), "institution_name": _institution(account),
                        "subtype": "RESERVE", "rate_label": rate, "balance_cents": cents})
    return out


def capitalize_name(name: str) -> str:
    return name if not name.isupper() else name.capitalize()


def active_positions(accounts: list[dict], investments: list[dict]) -> list[dict]:
    """O que está investido hoje: investimentos com saldo (tabela `investments`, atualizada a cada sincronização) e caixinhas.

    As contas do tipo INVESTMENT em `financial_accounts` ficaram de um código antigo e não são mais atualizadas: não entram.
    """
    out = reserved_positions(accounts)
    for row in investments:
        raw = row.get("raw_payload") or {}
        balance = int(row.get("balance_cents") or 0)
        if balance <= 0 or str(row.get("status") or "").upper() == "TOTAL_WITHDRAWAL":
            continue
        out.append({"id": str(row["id"]), "name": raw.get("name") or row.get("name") or "Investimento",
                    "institution_name": row.get("institution_name") or "", "subtype": raw.get("subtype") or row.get("type"),
                    "rate_label": _rate_label(raw), "balance_cents": balance})
    return out


def build(accounts: list[dict], investments: list[dict], txs: list[dict], today: date) -> dict:
    bank = sum(int(a.get("balance_cents") or 0) for a in accounts if _kind_of(a) == "BANK")
    cards = sum(int(a.get("balance_cents") or 0) for a in accounts if _kind_of(a) == "CREDIT")
    active = active_positions(accounts, investments)
    invested = sum(p["balance_cents"] for p in active)

    own = {str(a["id"]) for a in accounts if _kind_of(a) == "INVESTMENT"}
    flows = [{"id": str(t["id"]), "date": _day(t["transaction_date"]), "name": (t.get("description") or "Movimentação").strip(),
              "kind": flow_kind(t, own), "amount_cents": abs(int(t.get("amount_cents") or 0))} for t in txs if t.get("transaction_date")]
    flows = [f for f in flows if f["kind"] and f["date"] <= today.isoformat()]
    first = pl.add_months(pl.first_of(today), -(MONTHS - 1))
    months = []
    by_month: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for f in flows:
        by_month[f["date"][:7]][f["kind"]] += f["amount_cents"]
    for i in range(MONTHS):
        key = pl.month_key(pl.add_months(first, i))
        m = by_month.get(key, {})
        months.append({"month": key, "earned_cents": m.get("earning", 0), "applied_cents": m.get("application", 0),
                       "withdrawn_cents": m.get("withdrawal", 0)})
    # O banco só informa o saldo de hoje. O fim de cada mês anterior sai dele, desfazendo o que entrou, saiu e rendeu depois.
    level = invested
    for entry in reversed(months):
        entry["balance_cents"] = max(level, 0)
        level -= entry["applied_cents"] - entry["withdrawn_cents"] + entry["earned_cents"]

    def total(kind, since=None):
        return sum(f["amount_cents"] for f in flows if f["kind"] == kind and (since is None or f["date"] >= since))

    this_month = pl.month_key(today)
    year_start = first.isoformat()
    positions = [{**p, "share": round(p["balance_cents"] / invested, 4) if invested else 0} for p in active]
    positions.sort(key=lambda p: -p["balance_cents"])

    closed = []
    for row in investments:
        raw = row.get("raw_payload") or {}
        balance = int(row.get("balance_cents") or 0)
        item = {"id": str(row["id"]), "name": raw.get("name") or row.get("name") or "Investimento",
                "institution_name": row.get("institution_name") or "", "subtype": raw.get("subtype") or row.get("type"),
                "rate_label": _rate_label(raw), "purchase_date": _day(raw.get("purchaseDate")), "due_date": _day(raw.get("dueDate")),
                "balance_cents": balance, "status": row.get("status") or raw.get("status")}
        if balance <= 0 or str(item["status"] or "").upper() == "TOTAL_WITHDRAWAL":
            closed.append(item)
    closed.sort(key=lambda c: c["purchase_date"] or "", reverse=True)

    return {
        "today": today.isoformat(),
        "patrimony": {"net_cents": bank + invested - cards, "bank_cents": bank, "invested_cents": invested, "cards_cents": cards},
        "invested_cents": invested,
        "earned": {"month_cents": total("earning", this_month + "-01"), "year_cents": total("earning", year_start),
                   "total_cents": total("earning")},
        "applied_cents": total("application", year_start), "withdrawn_cents": total("withdrawal", year_start),
        "months": months,
        "positions": positions,
        "closed": closed,
        "movements": [f for f in flows if f["date"] >= year_start][:MAX_MOVES],
    }


@router.get("/investments")
def investments_overview(user_id: str = Depends(_user_id)):
    """Tudo da aba Investimentos: patrimônio, posições, rendimentos e movimentações."""
    return build(_rows("financial_accounts", user_id), _rows("investments", user_id), _transfers(user_id), date.today())
