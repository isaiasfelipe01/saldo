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


def _kind(tx: dict) -> str:
    """Rendimento, aplicação (dinheiro saindo da conta para investir) ou resgate (voltando)."""
    text = f"{tx.get('description') or ''} {tx.get('original_description') or ''}".lower()
    if tx.get("transaction_type") == "income" and any(word in text for word in EARNING_WORDS):
        return "earning"
    return "withdrawal" if tx.get("transaction_type") == "income" else "application"


def _transfers(user_id: str) -> list[dict]:
    rows, offset = [], 0
    while True:
        page = (supabase_client.table("transactions")
                .select("id,description,original_description,amount_cents,transaction_type,transaction_date,financial_account_id")
                .eq("user_id", user_id).eq("transaction_nature", "investment_transfer")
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

    flows = [{"id": str(t["id"]), "date": _day(t["transaction_date"]), "name": (t.get("description") or "Movimentação").strip(),
              "kind": _kind(t), "amount_cents": abs(int(t.get("amount_cents") or 0))} for t in txs if t.get("transaction_date")]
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
        "movements": flows[:60],
    }


@router.get("/investments")
def investments_overview(user_id: str = Depends(_user_id)):
    """Tudo da aba Investimentos: patrimônio, posições, rendimentos e movimentações."""
    return build(_rows("financial_accounts", user_id), _rows("investments", user_id), _transfers(user_id), date.today())
