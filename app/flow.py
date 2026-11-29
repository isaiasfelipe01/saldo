"""Fluxo de caixa: o que ainda há a pagar, gasto por dia, entradas previstas e saldo previsto mês a mês.

Puro, como planner.py: recebe linhas já lidas (contas do mês em `views`, lançamentos preparados por
`planner.prep_tx`, entradas previstas) e devolve estruturas simples, para ser testado sem o Supabase.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from app import planner as pl

FLOW_MONTHS = 3  # mês atual e os dois seguintes
# Entradas que não são renda: o dinheiro só muda de lugar (reserva, pagamento de fatura, transferência).
NOT_INCOME_CATEGORIES = {"investimentos", "pagamento cartao", "transferencia entre contas"}
# Categorias que não são consumo (o dinheiro só muda de lugar) e as que são obrigações, não gasto do dia a dia.
NOT_SPEND_CATEGORIES = NOT_INCOME_CATEGORIES
OBLIGATION_CATEGORIES = {"moradia", "dividas"}
NOT_INCOME_NATURES = pl.NOT_SPEND | {"credit_card_refund", "investment_income"}
_RECEIVED_PREFIX = re.compile(r"^(pix recebido|transfer[eê]ncia recebida|ted)\s*[-:]*\s*", re.I)
BILL_TYPE = {"fixed": "fixo", "installment": "fixo", "variable": "variavel", "card": "cartao"}


# --------------------------------------------------------------------------- contas em aberto

def open_views(views: list[dict]) -> list[dict]:
    return [v for v in views if v["status"] in ("overdue", "pending") and v["remaining_cents"] > 0]


def payment_cycle(views: list[dict], today: date, window_days: int) -> dict:
    """O que ainda falta pagar: atrasadas, o que está em aberto neste mês e o que vence logo (dentro da janela).

    Pagas todas as contas do mês, "A pagar" fica vazio: as do mês seguinte só entram a partir do dia 1º,
    ou antes se alguma vencer dentro da janela.
    """
    current = pl.month_key(today)
    items = [v for v in open_views(views) if v["month"] <= current or v["days_until"] <= window_days]
    items.sort(key=lambda v: (v["due_date"], v["name"]))
    cycle_month = next((m for m in sorted({v["month"] for v in items}) if m >= current), None)
    return {
        "month": cycle_month, "items": items, "count": len(items),
        "total_cents": sum(v["remaining_cents"] for v in items),
        "first_due": items[0]["due_date"] if items else None,
        "last_due": max(v["due_date"] for v in items) if items else None,
    }


def due_soon(views: list[dict], days: int) -> dict:
    """Contas em aberto que vencem em até `days` dias (atrasadas incluídas) e a próxima depois disso."""
    pending = sorted(open_views(views), key=lambda v: (v["due_date"], v["name"]))
    soon = [v for v in pending if v["days_until"] <= days]
    later = next((v for v in pending if v["days_until"] > days), None)
    return {"days": days, "items": soon, "total_cents": sum(v["remaining_cents"] for v in soon), "next": later}


# --------------------------------------------------------------------------- gasto por dia

def bill_payment_ids(occurrences: list[dict], bills: list[dict], txs: list[dict]) -> set[str]:
    """Lançamentos que são pagamento de conta fixa/variável/parcela: não são "gasto do dia a dia".

    Valem os já ligados a uma conta paga e, para as pagas à mão, os que citam o nome ou as palavras da conta.
    """
    skip = {str(row["transaction_id"]) for row in occurrences if row.get("transaction_id")}
    words = sorted({word for bill in bills if bill["kind"] in ("fixed", "variable", "installment") and bill.get("active", True)
                    for word in pl.keywords_of(bill) if len(word) >= 3})
    if words:
        for tx in txs:
            if (tx["type"] == "expense" and tx["nature"] not in pl.CARD_NATURES
                    and pl.mentions(tx["description"], words)):
                skip.add(tx["id"])
    return skip


def daily_skip_categories(categories: list[dict], bills: list[dict]) -> set[str]:
    """Categorias que ficam fora do gasto do dia a dia: não-consumo, moradia, dívidas e as das contas cadastradas."""
    bill_categories = {str(bill["category_id"]) for bill in bills
                       if bill.get("category_id") and bill["kind"] in ("fixed", "variable", "installment") and bill.get("active", True)}
    skipped = set()
    for row in categories:
        main = pl.fold((row.get("name") or "").split(pl.SEPARATOR)[0])
        if main in NOT_SPEND_CATEGORIES | OBLIGATION_CATEGORIES or str(row["id"]) in bill_categories:
            skipped.add(str(row["id"]))
    return skipped


def _day_totals(txs: list[dict], month: date, skip: set[str], skip_categories: set[str]) -> dict[int, dict]:
    days: dict[int, dict] = {}
    for tx in txs:
        if (not tx["date"] or pl.first_of(tx["date"]) != month or tx["id"] in skip
                or (tx["category_id"] and tx["category_id"] in skip_categories)):
            continue
        value = pl.spend_value(tx)
        if not value:
            continue
        slot = days.setdefault(tx["date"].day, {"cents": 0, "card_cents": 0})
        slot["cents"] += value
        if tx["nature"] in pl.CARD_NATURES:
            slot["card_cents"] += value
    return days


def _cumulative(days: dict[int, dict], last_day: int) -> list[int]:
    running, series = 0, []
    for day in range(1, last_day + 1):
        running += days.get(day, {}).get("cents", 0)
        series.append(running)
    return series


def spend_compare(txs: list[dict], today: date, skip: set[str], skip_categories: set[str] | None = None) -> dict:
    """Gasto acumulado do dia 1 até hoje neste mês e no anterior, sem contas fixas nem faturas."""
    skip_categories = skip_categories or set()
    month = pl.first_of(today)
    previous = pl.add_months(month, -1)
    last = today.day
    current_days = _day_totals(txs, month, skip, skip_categories)
    previous_days = _day_totals(txs, previous, skip, skip_categories)
    current, before = _cumulative(current_days, last), _cumulative(previous_days, last)
    crossing = None
    if current[-1] > before[-1]:
        # O dia em que o mês passou do anterior e não voltou a ficar abaixo.
        below = max((i for i in range(last) if current[i] <= before[i]), default=-1)
        day = below + 2
        totals = current_days.get(day, {})
        crossing = {"day": day, "spent_cents": totals.get("cents", 0), "card_cents": totals.get("card_cents", 0)}
    return {"month": pl.month_key(month), "previous_month": pl.month_key(previous), "day": last,
            "current": current, "previous": before,
            "current_cents": current[-1], "previous_cents": before[-1], "crossing": crossing}


# --------------------------------------------------------------------------- entradas

def is_income_entry(tx: dict, category_names: dict[str, str]) -> bool:
    """Entrada de dinheiro de verdade: salário, Pix recebido etc. Reserva, rendimento e transferência própria não."""
    if tx["type"] != "income" or tx["excluded"] or tx["provision"] or tx["nature"] in NOT_INCOME_NATURES:
        return False
    name = category_names.get(tx["category_id"] or "")
    return not name or pl.fold(name.split(pl.SEPARATOR)[0]) not in NOT_INCOME_CATEGORIES


def income_date(income: dict, month: date) -> date | None:
    """Dia em que a entrada prevista cai em `month`, ou None se ela não existe nesse mês."""
    if not income.get("active", True):
        return None
    start = pl.first_of(pl.to_date(income["month"]))
    if income["recurrence"] == "once":
        return pl.clamp_day(month, income["day"]) if month == start else None
    end = pl.first_of(pl.to_date(income["ends_on"])) if income.get("ends_on") else None
    if month < start or (end and month > end):
        return None
    return pl.clamp_day(month, income["day"])


def _amount_close(expected: int, actual: int) -> bool:
    return abs(actual - expected) <= max(500, int(expected * 0.15))


def match_incomes(slots: list[dict], received: list[dict]) -> dict[int, dict]:
    """Casa entradas previstas com o que já entrou: valor parecido e data a partir de uma semana antes.

    Cada lançamento cobre no máximo uma entrada; vale o mais próximo da data prevista.
    """
    pairs = []
    for index, slot in enumerate(slots):
        for tx in received:
            if (tx["date"] and tx["date"] >= slot["date"] - timedelta(days=7)
                    and _amount_close(slot["income"]["amount_cents"], tx["amount_cents"])):
                pairs.append((abs((tx["date"] - slot["date"]).days), index, tx["id"], tx))
    pairs.sort(key=lambda pair: pair[:3])
    used_tx: set[str] = set()
    matched: dict[int, dict] = {}
    for _, index, _, tx in pairs:
        if index in matched or tx["id"] in used_tx:
            continue
        matched[index] = tx
        used_tx.add(tx["id"])
    return matched


def _income_label(tx: dict, category_names: dict[str, str]) -> str:
    category = category_names.get(tx["category_id"] or "", "")
    main = category.split(pl.SEPARATOR)[0]
    if main and pl.fold(main) != "outros":
        return main
    text = _RECEIVED_PREFIX.sub("", tx["description"] or "").strip(" -:")
    return (text or "Entrada")[:40]


def _month_slots(month: date, today: date, incomes: list[dict], txs: list[dict],
                 category_names: dict[str, str]) -> tuple[list[dict], dict[int, dict], list[dict]]:
    """Entradas previstas do mês, quais já chegaram (índice → lançamento) e os recebimentos do mês."""
    slots = [{"income": income, "date": day} for income in incomes if (day := income_date(income, month))]
    slots.sort(key=lambda slot: (slot["date"], slot["income"]["name"]))
    received = ([tx for tx in txs if tx["date"] and pl.first_of(tx["date"]) == month and is_income_entry(tx, category_names)]
                if month <= pl.first_of(today) else [])
    return slots, match_incomes(slots, received), received


def month_incomes(month: date, today: date, incomes: list[dict], txs: list[dict],
                  category_names: dict[str, str]) -> tuple[list[dict], int]:
    """Linhas de entrada do mês e quanto ainda se espera receber (previstas que não chegaram e não passaram)."""
    slots, matched, received = _month_slots(month, today, incomes, txs, category_names)
    rows, still_expected = [], 0
    for index, slot in enumerate(slots):
        income = slot["income"]
        tx = matched.get(index)
        row = {"type": "entrada", "income_id": income["id"], "name": income["name"], "recurrence": income["recurrence"],
               "id": f"income-{income['id']}-{pl.month_key(month)}"}
        if tx:
            rows.append({**row, "date": tx["date"].isoformat(), "cents": tx["amount_cents"], "status": "received"})
            continue
        late = slot["date"] < today
        rows.append({**row, "date": slot["date"].isoformat(), "cents": income["amount_cents"],
                     "status": "late" if late else "expected"})
        if not late:
            still_expected += income["amount_cents"]
    taken = {tx["id"] for tx in matched.values()}
    for tx in received:
        if tx["id"] not in taken:
            rows.append({"type": "entrada", "income_id": None, "id": tx["id"], "name": _income_label(tx, category_names),
                         "description": tx["description"], "date": tx["date"].isoformat(), "cents": tx["amount_cents"],
                         "status": "received", "recurrence": None})
    return rows, still_expected


def expected_until(today: date, until: date, incomes: list[dict], txs: list[dict],
                   category_names: dict[str, str]) -> int:
    """Entradas previstas ainda por chegar entre hoje e `until` (inclusive)."""
    total, month = 0, pl.first_of(today)
    while month <= until:
        slots, matched, _ = _month_slots(month, today, incomes, txs, category_names)
        total += sum(slot["income"]["amount_cents"] for index, slot in enumerate(slots)
                     if index not in matched and today <= slot["date"] <= until)
        month = pl.add_months(month, 1)
    return total


# --------------------------------------------------------------------------- custo de vida

def living_cost_ids(categories: list[dict]) -> set[str]:
    """Categorias de despesa marcadas como custo de vida (o gasto essencial que entra na previsão do mês)."""
    return {str(row["id"]) for row in categories if row.get("living_cost") and row.get("type", "expense") == "expense"}


def outside_spending_ids(categories: list[dict]) -> set[str]:
    """Categorias que não são consumo (investimentos, pagamento de fatura, transferência entre contas)."""
    return {str(row["id"]) for row in categories
            if pl.fold((row.get("name") or "").split(pl.SEPARATOR)[0]) in NOT_SPEND_CATEGORIES}


def month_living_cost(txs: list[dict], month: date, ids: set[str]) -> int:
    """Quanto se gastou no mês nas categorias de custo de vida (compras no cartão pela data da compra, estornos abatem)."""
    return sum(pl.spend_value(tx) for tx in txs
               if tx["date"] and pl.first_of(tx["date"]) == month and tx["category_id"] in ids)


def living_cost_forecast(txs: list[dict], today: date, ids: set[str]) -> dict:
    """Custo de vida do mês atual: o que já foi, a média dos 3 meses anteriores e o que ainda se espera gastar.

    Esperado = o maior entre o já gasto e a média; ainda previsto = esperado − já gasto (nunca negativo).
    Só entram na média meses que têm lançamentos, para não puxar a média para baixo antes da conta existir.
    """
    month = pl.first_of(today)
    actual = month_living_cost(txs, month, ids)
    history = []
    for back in range(1, 7):
        previous = pl.add_months(month, -back)
        if any(tx["date"] and pl.first_of(tx["date"]) == previous for tx in txs):
            history.append(month_living_cost(txs, previous, ids))
        if len(history) == 3:
            break
    baseline = int(round(sum(history) / len(history))) if history else 0
    expected = max(actual, baseline)
    return {"month": pl.month_key(month), "actual_cents": actual, "baseline_cents": baseline, "expected_cents": expected,
            "remaining_cents": expected - actual, "months_used": len(history)}


def living_cost_history(txs: list[dict], today: date, ids: set[str], months: int = 6) -> list[dict]:
    """Custo de vida dos últimos `months` meses, do mais antigo ao atual (o atual ainda está em andamento)."""
    first = pl.first_of(today)
    out = []
    for back in range(months - 1, -1, -1):
        month = pl.add_months(first, -back)
        out.append({"month": pl.month_key(month), "cents": month_living_cost(txs, month, ids)})
    return out


def spend_rows(txs: list[dict], month: date, category_names: dict[str, str], living: set[str], outside: set[str],
               skip: set[str]) -> list[dict]:
    """Gastos do mês, um por compra, para a lista do Fluxo.

    Ficam de fora os pagamentos de conta (já aparecem como conta), as categorias que não são consumo e os estornos.
    As parcelas de uma mesma compra no cartão que o banco informa juntas (mesma data) viram uma linha só.
    """
    rows: list[dict] = []
    grouped: dict[tuple, dict] = {}
    for tx in txs:
        if not tx["date"] or pl.first_of(tx["date"]) != month or tx["id"] in skip:
            continue
        if tx["category_id"] and tx["category_id"] in outside:
            continue
        value = pl.spend_value(tx)
        if value <= 0:
            continue
        installment = tx.get("inst_total") and tx.get("inst_number")
        key = (tx["card_id"], pl.fold(tx["description"]), tx["date"], tx["inst_total"], tx.get("purchase_date")) if installment else None
        if key and key in grouped:
            row = grouped[key]
            row["cents"] += value
            row["installments"]["numbers"].append(tx["inst_number"])
            continue
        category = category_names.get(tx["category_id"] or "")
        row = {"id": tx["id"], "type": "gasto", "name": (tx["description"] or "Gasto").strip(), "date": tx["date"].isoformat(),
               "cents": value, "status": "spent", "living": bool(tx["category_id"] and tx["category_id"] in living),
               "category": category, "card": tx["nature"] in pl.CARD_NATURES}
        if installment:
            row["installments"] = {"total": tx["inst_total"], "numbers": [tx["inst_number"]], "each_cents": value}
            grouped[key] = row
        rows.append(row)
    for row in grouped.values():
        info = row["installments"]
        info["numbers"].sort()
        info["each_cents"] = int(round(row["cents"] / len(info["numbers"])))
    return rows


# --------------------------------------------------------------------------- saldo previsto por mês

def _bill_row(view: dict, carried: bool = False) -> dict:
    paid = view["status"] == "paid"
    return {"id": view["id"], "type": BILL_TYPE.get(view["kind"], "fixo"), "kind": view["kind"], "name": view["name"],
            "date": view["due_date"], "cents": (view["paid_cents"] or view["expected_cents"]) if paid else view["expected_cents"],
            "status": view["status"], "paid_on": view.get("paid_on"), "carried": carried,
            "included_cents": view.get("included_cents", 0), "included_from": view.get("included_from", []),
            "installment_number": view.get("installment_number"), "installment_count": view.get("installment_count")}


def build_flows(today: date, balance_cents: int, views: list[dict], txs: list[dict], incomes: list[dict],
                category_names: dict[str, str], living: set[str] | None = None, outside: set[str] | None = None,
                skip: set[str] | None = None, count: int = FLOW_MONTHS) -> list[dict]:
    """Para cada mês: o que entra, o custo de vida e o saldo previsto no fim dele.

    O saldo previsto soma as entradas esperadas e subtrai só o custo de vida que ainda falta gastar. As contas do mês
    (fixas, variáveis, faturas) aparecem na lista como lembrete, mas não entram na conta: o que elas pagam já está
    no custo de vida. No mês atual o ponto de partida é o saldo de hoje; nos seguintes, o saldo previsto do mês anterior.
    """
    living, outside, skip = living or set(), outside or set(), skip or set()
    first = pl.first_of(today)
    forecast = living_cost_forecast(txs, today, living)
    carry = balance_cents
    flows = []
    for offset in range(count):
        month = pl.add_months(first, offset)
        key = pl.month_key(month)
        current = offset == 0
        own = [v for v in views if v["month"] == key]
        carried = [v for v in views if current and v["month"] < key and v["status"] in ("overdue", "pending")
                   and v["remaining_cents"] > 0]
        # Uma fatura que ainda não tem nada lançado (R$ 0,00) não é movimento: some da lista até ter valor.
        own = [v for v in own if v["expected_cents"] > 0 or v["status"] != "pending"]
        bills = [_bill_row(v) for v in own] + [_bill_row(v, carried=True) for v in carried]
        income_rows, expected_income = month_incomes(month, today, incomes, txs, category_names)
        bills_open = sum(v["remaining_cents"] for v in own + carried if v["status"] in ("overdue", "pending"))
        paid = sum(row["cents"] for row in bills if row["status"] == "paid")
        spent = spend_rows(txs, month, category_names, living, outside, skip) if month <= first else []
        start = balance_cents if current else carry
        living_actual = forecast["actual_cents"] if current else 0
        living_expected = forecast["expected_cents"] if current else forecast["baseline_cents"]
        living_remaining = forecast["remaining_cents"] if current else forecast["baseline_cents"]
        end = start + expected_income - living_remaining
        rows = sorted(bills + income_rows + spent, key=lambda row: (row["date"], row["name"]))
        flows.append({
            "month": key, "current": current, "start_cents": start, "start_is_today": start == balance_cents,
            "income_cents": expected_income, "paid_cents": paid if current else 0, "remaining_cents": bills_open,
            "living_actual_cents": living_actual, "living_expected_cents": living_expected,
            "living_remaining_cents": living_remaining, "living_baseline_cents": forecast["baseline_cents"],
            "end_cents": end, "end_date": (pl.add_months(month, 1) - timedelta(days=1)).isoformat(), "items": rows,
        })
        carry = end
    return flows
