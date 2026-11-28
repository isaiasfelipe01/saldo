"""Regras automáticas de categoria: "descrição contém X" → categoria Y, só para lançamentos ainda sem categoria."""

from __future__ import annotations

from datetime import datetime, timezone

from app.database import supabase_client


def like_pattern(text: str) -> str:
    """Texto digitado → padrão do ILIKE, sem deixar `%` e `_` virarem curingas."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def apply_rule(user_id: str, rule: dict, category_type: str) -> int:
    """Coloca a categoria da regra nos lançamentos sem categoria que combinam. Devolve quantos mudaram.

    Só mexe no que o usuário nunca categorizou à mão e só em lançamentos do mesmo tipo da categoria
    (despesa em categoria de despesa, entrada em categoria de receita).
    """
    changed = (supabase_client.table("transactions")
               .update({"category_id": str(rule["category_id"]), "updated_at": datetime.now(timezone.utc).isoformat()})
               .eq("user_id", user_id).is_("category_id", "null").eq("user_edited_category", False)
               .eq("transaction_type", category_type)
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
