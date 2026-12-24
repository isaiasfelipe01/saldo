"""Regras do planejamento financeiro: contas do mês, detecção de pagamento, faturas e previsão.

Tudo aqui é puro (sem banco nem rede): recebe linhas já lidas e devolve estruturas simples,
para que o comportamento possa ser testado sem o Supabase.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import mean, median, pstdev

from app.cards import bill_month as _payload_bill_month, installment_info

BRAZIL = timezone(timedelta(hours=-3))  # sem horário de verão desde 2019
SEPARATOR = " / "
# Saídas que não são gasto: o dinheiro só muda de lugar.
NOT_SPEND = {"card_bill_payment", "internal_transfer", "investment_transfer"}
CARD_NATURES = {"credit_card_purchase", "credit_card_refund"}


# --------------------------------------------------------------------------- datas

def today_br() -> date:
    return datetime.now(BRAZIL).date()


def first_of(day: date) -> date:
    return day.replace(day=1)


def add_months(day: date, count: int) -> date:
    """Primeiro dia do mês `count` meses depois (ou antes) do mês de `day`."""
    year, index = divmod(day.year * 12 + day.month - 1 + count, 12)
    return date(year, index + 1, 1)


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def parse_month(value: str) -> date:
    year, month = value.split("-")[:2]
    return date(int(year), int(month), 1)


def clamp_day(month: date, day: int) -> date:
    """O dia pedido dentro do mês; dia 31 em fevereiro vira o último dia."""
    last = (add_months(month, 1) - timedelta(days=1)).day
    return month.replace(day=max(1, min(day, last)))


def to_date(value) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- texto

_PREFIXES = re.compile(
    r"^(pix (enviado|recebido)|compra no (debito|credito)|pagamento (efetuado|de convenio|de titulo|recebido)|"
    r"pagto eletron( cobranca)?|pix qr code (estatico|dinamico)( - des)?|transferencia (enviada|recebida)|"
    r"debito automatico|boleto)\s*[-:]*\s*")
_STOPWORDS = {"de", "do", "da", "dos", "das", "e", "a", "o", "ltda", "sa", "s", "me", "epp", "eireli", "comercio"}
# Palavras de operação que não dizem quem é o estabelecimento ("Pagamento Glacai", "Des Fulano Docto").
_NOISE_WORDS = {"pagamento", "pagto", "pgto", "recebto", "des", "docto", "dcto", "compra", "pix", "debito", "credito"}
_NOT_A_BILL = re.compile(r"recebto|recebimento|resgate|aplicacao|rendimento|saldo|estorno|transferencia|pagamento recebido")


def fold(text) -> str:
    """Minúsculas, sem acento e com espaços simples: base de toda comparação de texto."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(char for char in text if not unicodedata.combining(char)).lower()
    return " ".join(text.split())


def merchant_words(description) -> list[str]:
    """Palavras do estabelecimento, sem o tipo da operação ("Pix enviado - ...") nem números."""
    text = fold(description)
    for _ in range(3):
        stripped = _PREFIXES.sub("", text).lstrip(" -:")
        if stripped == text:
            break
        text = stripped
    text = re.sub(r"[^a-z\s]", " ", text.replace("*", " "))
    return [word for word in text.split() if word not in _STOPWORDS | _NOISE_WORDS and len(word) > 1]


def merchant_key(description) -> str:
    """Chave estável do estabelecimento: a primeira palavra significativa."""
    words = merchant_words(description)
    if not words:
        return fold(description)[:20]
    return words[0] if len(words[0]) >= 4 or len(words) == 1 else f"{words[0]} {words[1]}"


def display_name(description) -> str:
    words = merchant_words(description)[:3]
    return " ".join(word.capitalize() for word in words) or str(description or "Conta").strip()[:40]


def keywords_of(bill: dict) -> list[str]:
    words = [fold(word) for word in (bill.get("match_keywords") or []) if fold(word)]
    return words or [fold(bill.get("name"))]


def mentions(description, keywords: list[str]) -> bool:
    text = fold(description)
    return any(word and word in text for word in keywords)


# --------------------------------------------------------------------------- lançamentos

_PAYMENT_TEXT = re.compile(r"pagto|pgto|pagamento")
_NOT_PAYMENT = re.compile(r"estorno|reembolso|devolucao|cancelamento|credito de")


def is_card_payment(row: dict) -> bool:
    """Entrada no cartão que na verdade é o pagamento da fatura.

    Os bancos mandam "PAGTO ANTECIPADO PIX", "PAGAMENTO ON LINE" etc. como estorno ou "desconhecido";
    tratá-los como estorno abate a fatura e a zera depois que o usuário paga.
    """
    if row.get("transaction_type") != "income" or row.get("transaction_nature") not in ("credit_card_refund", "unknown", "", None):
        return False
    text = fold(row.get("description"))
    if _NOT_PAYMENT.search(text):
        return False
    return fold(row.get("raw_category")) == "credit card payment" or bool(_PAYMENT_TEXT.search(text))


# Como os bancos escrevem no extrato da conta o dinheiro que vai para caixinha/CDB e o que volta.
PUT_AWAY = re.compile(r"^(dinheiro (reservado|guardado)|aplicac(ao|oes))\b")
TAKEN_BACK = re.compile(r"^(dinheiro (retirado|resgatado)|resgate)\b(?!.*(pontos|cashback|milhas))")


def is_savings_move(row: dict) -> bool:
    """Dinheiro que só foi para a caixinha/CDB ou voltou: não é gasto nem entrada, mesmo que a Pluggy diga que é."""
    texts = [fold(row.get(key)) for key in ("raw_description", "original_description", "description")]
    return any(PUT_AWAY.match(text) or TAKEN_BACK.match(text) for text in texts)


def prep_tx(row: dict) -> dict:
    """Linha do banco → estrutura enxuta. `ccm`/`raw_description` vêm do raw_payload da Pluggy."""
    ccm = row.get("ccm") if isinstance(row.get("ccm"), dict) else {}
    payload = {"creditCardMetadata": ccm, "descriptionRaw": row.get("raw_description"),
               "description": row.get("description")}
    is_card = bool(row.get("credit_card_id")) or bool(ccm)
    parcel = installment_info(payload) if is_card else None
    nature = row.get("transaction_nature") or ""
    if is_card and is_card_payment(row):
        nature = "card_bill_payment"
    elif not is_card and nature in ("income", "expense") and is_savings_move(row):
        nature = "investment_transfer"
    return {
        "id": str(row["id"]),
        "description": row.get("description") or "",
        "amount_cents": abs(int(row.get("amount_cents") or 0)),
        "date": to_date(row.get("transaction_date")),
        "type": row.get("transaction_type") or "expense",
        "nature": nature,
        "category_id": str(row["category_id"]) if row.get("category_id") else None,
        "account_id": str(row["financial_account_id"]) if row.get("financial_account_id") else None,
        "card_id": str(row["credit_card_id"]) if row.get("credit_card_id") else None,
        "excluded": bool(row.get("excluded_from_income_expense")),
        "provision": bool(row.get("is_provision")),
        "bill_month": _payload_bill_month(payload) if is_card else None,
        "inst_number": parcel[0] if parcel else None,
        "inst_total": parcel[1] if parcel else None,
        "purchase_date": to_date(ccm.get("purchaseDate")),
        # Compra que a pessoa marcou como cancelada (e o estorno dela, quando o banco manda).
        "cancelled_on": to_date(row.get("cancelled_on")),
        "cancelled_mode": row.get("cancelled_mode"),
    }


def spend_value(tx: dict) -> int:
    """Quanto o lançamento pesa no gasto: compras somam, estornos de cartão abatem, o resto é zero."""
    if tx["provision"] or tx["excluded"] or tx["nature"] in NOT_SPEND or tx.get("cancelled_on"):
        return 0
    if tx["nature"] == "credit_card_refund":
        return -tx["amount_cents"]
    return tx["amount_cents"] if tx["type"] == "expense" else 0


# --------------------------------------------------------------------------- contas do mês

def status_of(occurrence: dict, today: date) -> str:
    """paid | skipped | overdue | pending, a partir do que está gravado e da data de hoje."""
    if occurrence["status"] in ("paid", "skipped"):
        return occurrence["status"]
    return "overdue" if occurrence["due_date"] < today else "pending"


def card_carryover(occurrences: list[dict], bills: list[dict]) -> dict[str, dict]:
    """Fatura de cartão ignorada continua devida: o valor entra na fatura seguinte do mesmo cartão.

    Devolve {id da fatura que recebe: {"cents": total que veio, "months": meses de origem}}. Só vale para
    faturas de cartão; uma conta fixa ignorada no mês simplesmente não vai ser paga.
    """
    card_bills = {str(bill["id"]) for bill in bills if bill.get("kind") == "card"}
    by_bill: dict[str, list[dict]] = {}
    for row in occurrences:
        if str(row["bill_id"]) in card_bills:
            by_bill.setdefault(str(row["bill_id"]), []).append(row)
    carried: dict[str, dict] = {}
    for rows in by_bill.values():
        cents, months = 0, []
        for row in sorted(rows, key=lambda r: to_date(r["due_date"]) or date.min):
            if row.get("status") == "skipped":
                if int(row.get("expected_cents") or 0) > 0:
                    cents += int(row["expected_cents"])
                    months.append(month_key(to_date(row["month"]) or to_date(row["due_date"])))
            elif cents:
                carried[str(row["id"])] = {"cents": cents, "months": months}
                cents, months = 0, []
    return carried


def amount_fits(bill: dict, expected: int, amount: int) -> bool:
    if expected <= 0:
        return True
    if bill["kind"] in ("fixed", "installment"):
        return abs(amount - expected) <= max(500, int(expected * 0.15))
    return expected * 0.2 <= amount <= expected * 5  # conta variável: só descarta valores absurdos


def match_payments(occurrences: list[dict], bills: dict[str, dict], txs: list[dict],
                   used: set[str]) -> list[dict]:
    """Casa pagamentos feitos com as contas pendentes.

    Cada lançamento paga no máximo uma conta. Vale o mais próximo do vencimento; em empate, a conta
    mais antiga. Não toca em contas já pagas, puladas ou confirmadas à mão.
    """
    pairs = []
    for occurrence in occurrences:
        bill = bills.get(occurrence["bill_id"])
        if not bill or bill["kind"] in ("card", "tracker") or occurrence["status"] != "pending":
            continue
        words = keywords_of(bill)
        for tx in txs:
            if tx["id"] in used or tx["type"] != "expense" or tx["nature"] in ("card_bill_payment", "investment_transfer"):
                continue
            if tx["date"] is None or not mentions(tx["description"], words):
                continue
            gap = (tx["date"] - occurrence["due_date"]).days
            if -10 <= gap <= 30 and amount_fits(bill, occurrence["expected_cents"], tx["amount_cents"]):
                pairs.append((abs(gap), occurrence["due_date"], occurrence["id"], tx))
    pairs.sort(key=lambda pair: (pair[0], pair[1]))
    taken_occurrences, found = set(), []
    for _, _, occurrence_id, tx in pairs:
        if occurrence_id in taken_occurrences or tx["id"] in used:
            continue
        taken_occurrences.add(occurrence_id)
        used.add(tx["id"])
        found.append({"occurrence_id": occurrence_id, "transaction_id": tx["id"],
                      "paid_cents": tx["amount_cents"], "paid_on": tx["date"]})
    return found


def match_card_payments(occurrences: list[dict], bills: dict[str, dict], cards: dict[str, dict],
                        txs: list[dict], used: set[str]) -> list[dict]:
    """Pagamentos de fatura: entradas "pagamento" na conta do próprio cartão perto do vencimento.

    Pagamentos parciais se somam; a fatura só é dada como paga quando cobre (quase) todo o valor.
    """
    payments, seen = [], set()
    for tx in txs:
        if tx["nature"] != "card_bill_payment" or tx["id"] in used or not tx["date"]:
            continue
        # O mesmo pagamento costuma vir duas vezes ("Pagamento recebido" e "PAGTO ANTECIPADO PIX").
        key = (tx["card_id"] or tx["account_id"], tx["date"], tx["amount_cents"])
        if key not in seen:
            seen.add(key)
            payments.append(tx)
    candidates = []
    for occurrence in occurrences:
        bill = bills.get(occurrence["bill_id"])
        card = cards.get(bill["credit_card_id"]) if bill and bill["kind"] == "card" else None
        if not card or occurrence["status"] != "pending":
            continue
        for tx in payments:
            if tx["card_id"] != card["id"] and tx["account_id"] != card.get("financial_account_id"):
                continue
            gap = (tx["date"] - occurrence["due_date"]).days
            if -25 <= gap <= 15:
                candidates.append((abs(gap), occurrence["due_date"], occurrence["id"], tx))
    candidates.sort(key=lambda pair: (pair[0], pair[1]))
    assigned: dict[str, list[dict]] = defaultdict(list)
    spent = set()
    for _, _, occurrence_id, tx in candidates:
        if tx["id"] in spent:
            continue
        spent.add(tx["id"])
        assigned[occurrence_id].append(tx)
    by_id = {occurrence["id"]: occurrence for occurrence in occurrences}
    found = []
    for occurrence_id, rows in assigned.items():
        paid = sum(row["amount_cents"] for row in rows)
        expected = by_id[occurrence_id]["expected_cents"]
        settled = paid >= expected * 0.9 or expected - paid <= 2000
        biggest = max(rows, key=lambda row: row["amount_cents"])
        used.update(row["id"] for row in rows)
        found.append({"occurrence_id": occurrence_id, "transaction_id": biggest["id"], "paid_cents": paid,
                      "paid_on": max(row["date"] for row in rows), "settled": settled})
    return found


# --------------------------------------------------------------------------- cartões

def _known(card: dict) -> list[dict]:
    """Faturas que o banco informou (vencimento e fechamento reais), da mais antiga à mais nova."""
    return sorted(card.get("calendar") or [], key=lambda row: row["due"])


def due_date_of(card: dict, month: str) -> date | None:
    """Vencimento da fatura de `month`: o que o banco informou; depois, o mesmo dia da última fatura conhecida."""
    rows = _known(card)
    for row in rows:
        if month_key(row["due"]) == month:
            return row["due"]
    if rows:
        return clamp_day(parse_month(month), rows[-1]["due"].day)
    return clamp_day(parse_month(month), card["due_day"]) if card.get("due_day") else None


def closing_of(card: dict, month: str) -> date | None:
    rows = _known(card)
    for row in rows:
        if month_key(row["due"]) == month:
            return row["closing"]
    if rows:
        gap = (rows[-1]["due"] - rows[-1]["closing"]).days  # o fechamento anda junto com o vencimento
        return due_date_of(card, month) - timedelta(days=gap)
    return None


def _skipped(card: dict) -> set[str]:
    """Meses sem fatura: o banco mudou o vencimento e o ciclo anterior ficou mais longo (a fatura de novembro virou a de dezembro)."""
    rows, out = _known(card), set()
    for before, after in zip(rows, rows[1:]):
        month = add_months(first_of(before["due"]), 1)
        while month < first_of(after["due"]):
            out.add(month_key(month))
            month = add_months(month, 1)
    return out


def prev_closing(card: dict, month: str) -> date | None:
    """Fechamento da fatura anterior a `month`: de onde começa o ciclo dela."""
    skipped, back = _skipped(card), add_months(parse_month(month), -1)
    while month_key(back) in skipped:
        back = add_months(back, -1)
    return closing_date(card, month_key(back))


def due_shift(card: dict) -> int:
    """1 quando o vencimento cai no mês seguinte ao fechamento (vence dia 10, fecha dia 29)."""
    if _known(card):
        return 0
    closing, due = card.get("closing_day"), card.get("due_day")
    return 1 if closing and due and due < closing else 0


def dates_trusted(card: dict) -> bool:
    """Fechamento e vencimento informados e diferentes: o banco costuma repetir um padrão (dia 1 e dia 1)."""
    if _known(card):
        return True
    closing, due = card.get("closing_day"), card.get("due_day")
    return bool(closing and due and closing != due)


def _own_date(tx: dict) -> bool:
    """A parcela traz a data em que ela mesma cai, e não a da compra (cada banco faz de um jeito).

    A primeira cai na data da compra; as outras, cerca de um mês depois a cada número.
    """
    bought, number = tx.get("purchase_date"), tx.get("inst_number")
    return bool(bought and number and tx["date"] and (tx["date"] - bought).days >= 25 * (number - 1))


def bill_month_of(tx: dict, card: dict, fallback: str) -> str:
    """Mês do vencimento da fatura em que a compra entra.

    Com as datas do cartão confiáveis, vale a data da compra: é o que bate com o valor cobrado.
    O rótulo da Pluggy (mês do fechamento, nem sempre consistente) serve às parcelas futuras que
    carregam a data da compra original, e a cartões sem datas confiáveis. Parcela com data própria segue a data:
    quando o banco pula uma fatura, o rótulo continua contando o mês que não existiu.
    """
    closing, due, day = card.get("closing_day"), card.get("due_day"), tx["date"]
    if _known(card) and day and (not (tx["bill_month"] and tx["inst_total"]) or _own_date(tx)):
        base = first_of(day)
        skipped = _skipped(card)
        for step in (0, 1, 2, -1):
            month = month_key(add_months(base, step))
            before = prev_closing(card, month)
            if month not in skipped and before and before < day <= closing_of(card, month):
                return month
    by_label = bool(tx["bill_month"]) and (tx["inst_total"] or not dates_trusted(card) or not day)
    if by_label:
        return month_key(add_months(parse_month(tx["bill_month"]), due_shift(card)))
    if closing and due and day:
        return month_key(add_months(first_of(day), (1 if day.day > closing else 0) + due_shift(card)))
    if tx["bill_month"]:
        return month_key(add_months(parse_month(tx["bill_month"]), due_shift(card)))
    return fallback


def card_purchases(card_id: str, txs: list[dict]) -> list[dict]:
    return [tx for tx in txs if tx["card_id"] == card_id and tx["nature"] in CARD_NATURES and not tx["provision"]]


def bill_value(tx: dict) -> int:
    if tx.get("void"):
        return 0
    return -tx["amount_cents"] if tx["nature"] == "credit_card_refund" else tx["amount_cents"]


def closing_date(card: dict, month: str) -> date | None:
    """Dia em que a fatura de `month` (mês do vencimento) fecha."""
    if _known(card):
        return closing_of(card, month)
    closing, due = card.get("closing_day"), card.get("due_day")
    if not closing:
        return None
    return clamp_day(add_months(parse_month(month), -due_shift(card)), closing)


def card_fallback_month(card: dict, purchases: list[dict], today: date) -> str:
    """Fatura assumida para compras sem rótulo nem datas do cartão: a mais recente que o banco informou."""
    known = [tx["bill_month"] for tx in purchases if tx["bill_month"]]
    return month_key(add_months(parse_month(max(known)), due_shift(card))) if known else month_key(today)


def installment_plans(card: dict, purchases: list[dict], today: date) -> list[dict]:
    """Compras parceladas em andamento no cartão, com o mês de cada parcela (vista ou projetada)."""
    fallback = card_fallback_month(card, purchases, today)
    groups = defaultdict(list)
    for tx in purchases:
        if tx["inst_total"] and tx["inst_number"] and not tx.get("settled"):
            groups[(fold(tx["description"]), tx["inst_total"], tx["amount_cents"])].append(tx)
    # Uma mesma compra costuma chegar com duas descrições ("MERCADOLIVRE*MERCADOLIVRE" na parcela 1 e
    # "MERCADOLIVRE*MERC" nas outras) e valores que diferem em centavos. Contá-las separadas dobra as parcelas.
    # Mesmo estabelecimento, mesmo total de parcelas e mesma data de compra = mesma compra.
    merged: dict[tuple, list[dict]] = {}
    for key, rows in groups.items():
        bought = next((tx["purchase_date"] for tx in rows if tx.get("purchase_date")), None)
        signature = (merchant_key(rows[0]["description"]), key[1], bought) if bought else key
        merged.setdefault(signature, []).extend(rows)
    current = month_key(today)
    plans = []
    for rows in merged.values():
        total = rows[0]["inst_total"]
        seen, amounts = {}, {}
        for tx in sorted(rows, key=lambda row: row["inst_number"]):
            seen[tx["inst_number"]] = bill_month_of(tx, card, fallback)
            amounts[tx["inst_number"]] = tx["amount_cents"]
        anchor = max(seen)
        amount = amounts[anchor]  # parcelas ainda não lançadas seguem o valor da mais recente
        base = parse_month(seen[anchor])
        months = {number: seen.get(number) or month_key(add_months(base, number - anchor))
                  for number in range(1, total + 1)}
        remaining = [number for number, month in months.items() if month >= current]
        if not remaining:
            continue
        latest = next(tx for tx in rows if tx["inst_number"] == anchor)
        plans.append({
            "source": "card", "card_id": card["id"], "name": display_name(latest["description"]) or "Compra parcelada",
            "installment_cents": amount, "total": total,
            "number": min(remaining), "remaining": len(remaining),
            "remaining_cents": sum(amounts.get(number, amount) for number in remaining),
            "next_month": months[min(remaining)], "final_month": months[total],
            "months": months, "seen": sorted(seen), "amounts": amounts,
        })
    plans.sort(key=lambda plan: (plan["final_month"], -plan["installment_cents"]))
    return plans


def variable_average(card: dict, purchases: list[dict], today: date) -> int:
    """Gasto à vista que costuma cair numa fatura: média das últimas faturas já fechadas."""
    fallback = card_fallback_month(card, purchases, today)
    totals: dict[str, int] = defaultdict(int)
    for tx in purchases:
        if not tx["inst_total"]:
            totals[bill_month_of(tx, card, fallback)] += bill_value(tx)
    closed = sorted(month for month in totals if month < month_key(today))[-3:]
    return int(mean(max(totals[month], 0) for month in closed)) if closed else 0


def card_months(card: dict, purchases: list[dict], plans: list[dict], today: date, count: int,
                hint: tuple[str, int] | None = None) -> list[dict]:
    """Fatura de cada mês: o que já está lançado, parcelas ainda não lançadas e uma estimativa.

    `hint` é (mês, valor) da fatura que o próprio cartão informa; vale como piso do que já está lançado.
    """
    fallback = card_fallback_month(card, purchases, today)
    posted: dict[str, int] = defaultdict(int)
    variable_posted: dict[str, int] = defaultdict(int)
    returned: dict[str, int] = defaultdict(int)
    for tx in purchases:
        month = bill_month_of(tx, card, fallback)
        if tx.get("cancel_credit"):
            returned[month] += tx["amount_cents"]
            continue
        posted[month] += bill_value(tx)
        if not tx["inst_total"]:
            variable_posted[month] += bill_value(tx)
    average = variable_average(card, purchases, today)
    limit = int(card.get("limit_total_cents") or 0)
    if limit > 0:
        average = min(average, limit)  # ninguém gasta mais do que o limite numa fatura
    start = add_months(first_of(today), -1)
    current = month_key(today)
    out = []
    credit = 0
    for offset in range(count):
        month = month_key(add_months(start, offset))
        items = [{"name": plan["name"], "number": number, "total": plan["total"],
                  "amount_cents": plan["amounts"].get(number, plan["installment_cents"]), "projected": number not in plan["seen"]}
                 for plan in plans for number, m in plan["months"].items()
                 if m == month and (number in plan["seen"] or month >= current)]
        projected = sum(item["amount_cents"] for item in items if item["projected"])
        closes = closing_date(card, month) if dates_trusted(card) else None
        is_open = month >= current if closes is None else today <= closes
        estimated = max(0, average - variable_posted.get(month, 0)) if is_open else 0
        posted_total = max(posted.get(month, 0), 0)
        if hint and hint[0] == month and hint[1] > posted_total:
            posted_total = hint[1]
        known = _known(card)
        if known and month == month_key(add_months(first_of(known[-1]["due"]), 1)):
            posted_total = max(posted_total - known[-1]["credit_cents"], 0)  # sobra paga na fatura anterior abate esta
        # Crédito de compra cancelada: abate esta fatura e, se passar do valor dela, o resto abate as seguintes.
        credit += returned.get(month, 0)
        used = min(credit, posted_total + projected)
        credit -= used
        posted_total, projected = posted_total - min(used, posted_total), projected - max(used - posted_total, 0)
        out.append({"month": month, "posted_cents": posted_total, "installments_cents": projected,
                    "estimated_cents": estimated, "total_cents": posted_total + projected + estimated, "open": is_open,
                    "closing_date": closes.isoformat() if closes else None, "locked": False, "items": items})
    return out


# --------------------------------------------------------------------------- compra cancelada

CANCEL_SETTLED, CANCEL_CREDIT = "settled", "credit"
_CLOSE = 100  # centavos: a primeira parcela costuma diferir das outras em alguns


def same_purchase(source: dict, purchases: list[dict]) -> list[dict]:
    """A compra inteira, uma linha por parcela, a partir de qualquer uma delas.

    A mesma compra chega com descrições e datas que variam entre as parcelas; o que não muda é o estabelecimento,
    o total de parcelas e a data da compra.
    """
    if not source["inst_total"]:
        return [source]
    bought, key = source.get("purchase_date"), merchant_key(source["description"])

    def matches(tx: dict) -> bool:
        if (tx["nature"] != "credit_card_purchase" or tx["card_id"] != source["card_id"]
                or tx["inst_total"] != source["inst_total"] or not tx["inst_number"]
                or abs(tx["amount_cents"] - source["amount_cents"]) > max(_CLOSE, source["amount_cents"] // 50)):
            return False
        if bought and tx.get("purchase_date"):
            return tx["purchase_date"] == bought and merchant_key(tx["description"]) == key
        return fold(tx["description"]) == fold(source["description"])

    parcels = {source["inst_number"]: source}
    for tx in purchases:
        if matches(tx):
            parcels.setdefault(tx["inst_number"], tx)
    return [parcels[number] for number in sorted(parcels, key=lambda n: n or 0)]


def _parcels(card: dict, group: list[dict], fallback: str) -> list[tuple[str, int]]:
    """(fatura, valor) de cada parcela da compra; as que o banco ainda não listou seguem o ritmo mensal."""
    total = group[0]["inst_total"]
    if not total:
        return [(bill_month_of(group[0], card, fallback), group[0]["amount_cents"])]
    seen = {tx["inst_number"]: (bill_month_of(tx, card, fallback), tx["amount_cents"]) for tx in group}
    anchor = max(seen)
    base, amount = parse_month(seen[anchor][0]), seen[anchor][1]
    return [seen.get(number) or (month_key(add_months(base, number - anchor)), amount) for number in range(1, total + 1)]


def cancellation(card: dict, group: list[dict], purchases: list[dict], today: date, on: date, mode: str) -> dict:
    """O que muda nas faturas quando a compra `group` é cancelada em `on`.

    `settled`: as parcelas que ainda viriam deixam de contar e volta só o que já tinha sido cobrado.
    `credit`: volta o valor inteiro de uma vez e as parcelas seguem sendo cobradas.
    Nos dois casos a compra termina custando zero. Se o banco já mandou o estorno, ele fica sem valor próprio
    (contaria duas vezes) e só empresta a data.
    """
    fallback = card_fallback_month(card, purchases, today)
    parcels = _parcels(card, group, fallback)
    total = sum(cents for _, cents in parcels)
    key, first = merchant_key(group[0]["description"]), group[0].get("purchase_date") or group[0]["date"]
    probe = {"date": on, "bill_month": None, "inst_total": group[0]["inst_total"] or 1}
    billed = sum(cents for month, cents in parcels if month < bill_month_of(probe, card, fallback))
    likely = [cents for cents in (total, billed, group[0]["amount_cents"]) if cents]
    refunds = [tx for tx in purchases if tx["nature"] == "credit_card_refund" and tx["date"] and (not first or tx["date"] >= first)
               and (abs(tx["amount_cents"] - total) <= _CLOSE or (
                   merchant_key(tx["description"]) == key and any(abs(tx["amount_cents"] - cents) <= _CLOSE for cents in likely)))]
    if refunds:
        probe["date"] = min(tx["date"] for tx in refunds)
    month = bill_month_of(probe, card, fallback)
    billed = sum(cents for parcel_month, cents in parcels if parcel_month < month)
    return {
        "month": month, "date": probe["date"], "mode": mode, "total_cents": total, "billed_cents": billed,
        "billed_count": sum(1 for parcel_month, _ in parcels if parcel_month < month), "count": len(parcels),
        "credit_cents": total if mode == CANCEL_CREDIT else billed,
        "refund_ids": [tx["id"] for tx in refunds], "refund_cents": sum(tx["amount_cents"] for tx in refunds),
    }


def cancelled_groups(card: dict, purchases: list[dict], today: date) -> list[tuple[list[dict], dict]]:
    """Cada compra cancelada do cartão: (parcelas, efeito nas faturas)."""
    marked = [tx for tx in purchases if tx.get("cancelled_on") and tx["nature"] == "credit_card_purchase"]
    ordered = sorted(purchases, key=lambda tx: not tx.get("cancelled_on"))
    found, done = [], set()
    for tx in marked:
        if tx["id"] in done:
            continue
        group = same_purchase(tx, ordered)
        done |= {row["id"] for row in group}
        mode = CANCEL_CREDIT if tx.get("cancelled_mode") == CANCEL_CREDIT else CANCEL_SETTLED
        found.append((group, cancellation(card, group, purchases, today, tx["cancelled_on"], mode)))
    return found


def invoice_purchases(card: dict, txs: list[dict], today: date) -> list[dict]:
    """Compras e estornos do cartão, já com o efeito das compras canceladas: é o que forma as faturas."""
    purchases = card_purchases(str(card["id"]), txs)
    groups = cancelled_groups(card, purchases, today)
    if not groups:
        return purchases
    fallback = card_fallback_month(card, purchases, today)
    changed: dict[str, dict] = {}
    credits = []
    for group, effect in groups:
        settled = effect["mode"] == CANCEL_SETTLED
        for tx in group:
            changed[tx["id"]] = {"cancelled_on": tx.get("cancelled_on") or effect["date"], "settled": settled,
                                 "void": settled and bill_month_of(tx, card, fallback) >= effect["month"]}
        for refund_id in effect["refund_ids"]:
            changed[refund_id] = {"cancelled_on": effect["date"], "void": True, "hidden": True}
        if effect["credit_cents"] > 0:
            credits.append({**group[0], "id": f"cancel:{group[0]['id']}", "nature": "credit_card_refund", "type": "income",
                            "amount_cents": effect["credit_cents"], "date": effect["date"], "bill_month": None,
                            "inst_number": None, "inst_total": group[0]["inst_total"] or 1, "cancelled_on": effect["date"],
                            "cancel_credit": True})
    return [{**tx, **changed.get(tx["id"], {})} for tx in purchases] + credits


def is_closed(card: dict, month: str, today: date) -> bool:
    """A fatura já fechou e deu tempo de os últimos lançamentos chegarem (1 dia depois do fechamento)."""
    closes = closing_date(card, month) if dates_trusted(card) else None
    return closes is not None and today > closes + timedelta(days=1)


# --------------------------------------------------------------------------- acompanhamentos (mercado etc.)

def family_ids(category_id: str | None, categories: list[dict]) -> set[str]:
    """A categoria e, se for principal, todas as suas subcategorias."""
    target = next((row for row in categories if str(row["id"]) == category_id), None)
    if not target:
        return set()
    name = target.get("name") or ""
    ids = {str(target["id"])}
    if SEPARATOR not in name:
        ids |= {str(row["id"]) for row in categories
                if row.get("type") == target.get("type") and (row.get("name") or "").startswith(name + SEPARATOR)}
    return ids


def tracker_matches(bill: dict, tx: dict, categories_in: set[str]) -> bool:
    if bill.get("category_id") and tx["category_id"] in categories_in:
        return True
    words = [fold(word) for word in (bill.get("match_keywords") or []) if fold(word)]
    return bool(words) and mentions(tx["description"], words)


def tracker_series(bill: dict, txs: list[dict], categories: list[dict], today: date, months: int = 6) -> dict:
    """Gasto do acompanhamento mês a mês, a média dos três meses anteriores e o ritmo do mês atual."""
    ids = family_ids(str(bill["category_id"]) if bill.get("category_id") else None, categories)
    per_month: dict[str, int] = defaultdict(int)
    for tx in txs:
        if tx["date"] and tracker_matches(bill, tx, ids):
            per_month[month_key(tx["date"])] += spend_value(tx)
    current = month_key(today)
    keys = [month_key(add_months(first_of(today), -back)) for back in range(months - 1, -1, -1)]
    previous = [per_month.get(key, 0) for key in keys[:-1]][-3:]
    spent = per_month.get(current, 0)
    days = (add_months(first_of(today), 1) - first_of(today)).days
    pace = int(spent / max(today.day, 1) * days) if spent > 0 else 0
    return {"months": [{"month": key, "spent_cents": per_month.get(key, 0)} for key in keys],
            "spent_cents": spent, "average_cents": int(mean(previous)) if previous else 0,
            "projected_cents": pace}


# --------------------------------------------------------------------------- sugestões

def suggest_bills(txs: list[dict], bills: list[dict], today: date) -> list[dict]:
    """Gastos que se repetem todo mês e ainda não estão cadastrados, para o usuário aceitar com um toque."""
    covered = [word for bill in bills for word in keywords_of(bill)]
    since = add_months(first_of(today), -5)
    groups = defaultdict(list)
    for tx in txs:
        if (tx["date"] and tx["date"] >= since and tx["type"] == "expense" and not tx["provision"]
                and tx["nature"] not in NOT_SPEND and tx["nature"] != "card_bill_payment" and not tx["inst_total"]):
            key = merchant_key(tx["description"])
            if _NOT_A_BILL.search(fold(tx["description"])):
                continue
            if key and not any(word in key or key in word for word in covered):
                groups[key].append(tx)
    out = []
    for key, rows in groups.items():
        months = {month_key(tx["date"]) for tx in rows}
        amounts = [tx["amount_cents"] for tx in rows]
        if len(months) < 3 or mean(amounts) < 1500:
            continue
        per_month = len(rows) / len(months)
        spread = pstdev(amounts) / mean(amounts) if len(amounts) > 1 else 0
        kind = "tracker" if per_month >= 1.6 else ("fixed" if spread < 0.08 else "variable")
        latest = max(rows, key=lambda tx: tx["date"])
        categories = Counter(tx["category_id"] for tx in rows if tx["category_id"])
        out.append({
            "name": display_name(latest["description"]), "kind": kind, "keywords": [key],
            "amount_cents": int(median(amounts)) if kind != "tracker" else int(sum(amounts) / len(months)),
            "due_day": int(median([tx["date"].day for tx in rows])) if kind != "tracker" else None,
            "category_id": categories.most_common(1)[0][0] if categories else None,
            "months": len(months),
        })
    out.sort(key=lambda item: (-item["months"], -item["amount_cents"]))
    return out[:10]
