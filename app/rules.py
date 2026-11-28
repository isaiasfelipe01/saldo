"""Regras automáticas de categoria: "descrição contém X" → categoria Y.

A regra é o jeito do usuário dizer como categorizar: vale para todo lançamento do mesmo tipo (despesa ou entrada)
que ele NÃO categorizou à mão, tenha ou não categoria hoje. Assim ela também corrige o histórico e as categorias
que a sincronização escolheu sozinha. O que o usuário editou à mão nunca muda.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.database import supabase_client


def like_pattern(text: str) -> str:
    """Texto digitado → padrão do ILIKE, sem deixar `%` e `_` virarem curingas."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def apply_rule(user_id: str, rule: dict, category_type: str) -> int:
    """Coloca a categoria da regra nos lançamentos que combinam. Devolve quantos mudaram de categoria.

    Só mexe no que o usuário nunca categorizou à mão e só em lançamentos do mesmo tipo da categoria
    (despesa em categoria de despesa, entrada em categoria de receita). Quem já está na categoria da regra não conta.
    """
    category_id = str(rule["category_id"])
    changed = (supabase_client.table("transactions")
               .update({"category_id": category_id, "updated_at": datetime.now(timezone.utc).isoformat()})
               .eq("user_id", user_id).eq("user_edited_category", False)
               .eq("transaction_type", category_type)
               .or_(f"category_id.is.null,category_id.neq.{category_id}")
               .ilike("description", like_pattern(rule["match_text"])).execute().data or [])
    return len(changed)


def apply_all(user_id: str) -> int:
    """Aplica todas as regras (depois de uma sincronização trazer lançamentos novos)."""
    rules = supabase_client.table("category_rules").select("*").eq("user_id", user_id).execute().data or []
    if not rules:
        return 0
    types = {str(row["id"]): row["type"] for row in
             (supabase_client.table("categories").select("id,type").eq("user_id", user_id).execute().data or [])}
    return sum(apply_rule(user_id, rule, types[str(rule["category_id"])])
               for rule in rules if str(rule["category_id"]) in types)
